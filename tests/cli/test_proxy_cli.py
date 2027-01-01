"""Tests for ``memtomem_stm.cli.proxy`` — the user-facing proxy management CLI.

The CLI has no dedicated tests (issue #73). Logic worth locking in:

- ``_load`` config-corruption handling (silently broken CLI would otherwise
  give no error signal).
- ``add``'s security-relevant validations — dangerous env keys, duplicate
  prefixes, prefix format rules.
- Golden-path end-to-end flow: ``add`` → ``list``/``status`` → ``remove``.

Uses ``click.testing.CliRunner`` and a tmp path for the config — no real
home directory is touched.
"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner

from memtomem_stm.cli.proxy import cli
from memtomem_stm.mms.secrets import REDACTED_DISPLAY
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult
from helpers import claude_key, set_home

_FAKE_SERVER = Path(__file__).resolve().parents[1] / "_fake_memtomem_server.py"


def _cand(
    name: str,
    source: str = "Claude Code (user)",
    *,
    entry: dict | None = None,
    raw: dict | None = None,
    source_ref: dict | None = None,
    duplicates: tuple = (),
    conflicts: tuple = (),
):
    """Build a discovery-shaped candidate record for tests.

    One builder rather than a literal per test: the record's required fields
    are the point of #987, and a hand-built dict that omitted one is exactly
    what the four refusal sites used to disagree about. ``entry`` and ``raw``
    each derive from the other when only one is given, so a test states the
    half it cares about; a label with no source spec gets a synthetic one
    (``managed`` defaults to true, which is how an unrecognized label was
    classified before).
    """
    import dataclasses

    from memtomem_stm.cli.proxy import (
        _SOURCE_BY_LABEL,
        _DiscoveredCandidate,
        _normalize_client_entry,
        _SourceSpec,
    )

    spec = _SOURCE_BY_LABEL.get(source)
    if spec is None:
        spec = _SourceSpec(source, source.lower().replace(" ", "-"), None)
    if entry is None:
        assert raw is not None, "give the builder an entry, a raw entry, or both"
        entry = _normalize_client_entry(raw)
        assert entry is not None, f"raw entry is not importable: {raw!r}"
    else:
        entry = {"transport": "stdio", **entry}
    if raw is None:
        raw = {
            k: v
            for k, v in entry.items()
            if k not in ("transport", "compression", "max_result_chars")
        }
    record = _DiscoveredCandidate.from_scan(
        name,
        spec,
        raw=raw,
        entry=entry,
        source_ref=source_ref if source_ref is not None else {"kind": spec.kind},
    )
    if duplicates or conflicts:
        record = dataclasses.replace(
            record, duplicates=tuple(duplicates), conflicts=tuple(conflicts)
        )
    return record


def _conflict(source: str, source_ref: dict | None = None):
    """A `_ConflictRecord` for the label, with its structured source."""
    from memtomem_stm.cli.proxy import _SOURCE_BY_LABEL, _ConflictRecord

    spec = _SOURCE_BY_LABEL.get(source)
    kind = spec.kind if spec is not None else source.lower().replace(" ", "-")
    return _ConflictRecord(source, source_ref if source_ref is not None else {"kind": kind})


def _probe_ok(
    tools: int = 1,
    overflowing: tuple[str, ...] = (),
    description_chars: tuple[tuple[str, int], ...] = (),
) -> StagedProbeResult:
    """Fully-successful staged probe result for fake ``_probe_servers``."""
    return StagedProbeResult(
        stage=ProbeStage.TOOLS_DISCOVERED,
        tools=tools,
        overflowing=overflowing,
        description_chars=description_chars,
    )


@pytest.fixture(autouse=True)
def _hermetic_home(monkeypatch, tmp_path: Path) -> Path:
    """Repoint ``$HOME`` at a sandbox for every test in this module.

    The mutating commands acquire the cross-process write lock at
    ``~/.memtomem/.stm_proxy.lock`` and prune appends to
    ``~/.memtomem/pruned_upstreams.json`` (#475 PR2) — both resolved via
    ``Path.home()`` at call time, so without this the suite would write
    into the developer's real home (violating the module contract above).
    Tests that build their own sandbox home still win: class/function
    fixtures run after module-level autouse ones. Named ``hermetic-home``
    so tests that ``mkdir`` their own ``tmp_path / "home"`` don't collide.
    """
    home = tmp_path / "hermetic-home"
    home.mkdir()
    set_home(monkeypatch, home)
    for key in (
        "MEMTOMEM_STM_HOOK__USE_DAEMON",
        "MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS",
        "MEMTOMEM_STM_SURFACING__USE_DAEMON",
        "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS",
        "MEMTOMEM_STM_SURFACING__PERSIST_QUERY_TEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def config(tmp_path: Path) -> Path:
    """Fresh config path inside a tmp dir — never collides with $HOME."""
    return tmp_path / "stm_proxy.json"


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


_POLICY_FLAT = (
    "MEMTOMEM_STM_SURFACING__USE_DAEMON",
    "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS",
    "MEMTOMEM_STM_SURFACING__PERSIST_QUERY_TEXT",
)


def _assert_registration_channel(env: dict[str, str]) -> None:
    """The registration as written carries ``MEMTOMEM_STM_SERVER_FLAGS``, and
    it decodes to the flat policy values beside it (#1544)."""
    from memtomem_stm.cli.host_runtime import decode_server_flags_channel

    assert "MEMTOMEM_STM_SERVER_FLAGS" in env, sorted(env)
    channel = decode_server_flags_channel(env["MEMTOMEM_STM_SERVER_FLAGS"])
    assert channel == {name: env[name] for name in _POLICY_FLAT}


def _cli_env(args: list[str], flag: str) -> dict[str, str]:
    """``KEY=VALUE`` pairs that follow *flag* in a host CLI command."""
    return dict(args[i + 1].split("=", 1) for i, word in enumerate(args) if word == flag)


def _cfg_args(config: Path) -> list[str]:
    """Shared ``--config`` flag for sub-tests."""
    return ["--config", str(config)]


def _config_with_origin() -> dict:
    """Config payload with one origin-bearing entry (secret in
    ``origin.original.env``) and one plain entry — shared by the
    ``status --json`` / ``list --json`` redaction tests (#475)."""
    return {
        "enabled": True,
        "upstream_servers": {
            "gh": {
                "prefix": "gh",
                "transport": "stdio",
                "command": "npx",
                "origin": {
                    "schema_version": 1,
                    "source": {"kind": "claude-user", "pruned": False},
                    "duplicates": [{"kind": "claude-desktop", "pruned": False}],
                    "imported_at": "2026-06-11T05:00:00Z",
                    "original": {
                        "command": "npx",
                        "env": {"GITHUB_TOKEN": "ghp_supersecret"},
                    },
                },
            },
            "plain": {"prefix": "pl", "command": "uvx"},
        },
    }


def _config_with_active_secrets() -> dict:
    """Config whose *active* (non-origin) ``env`` / ``headers`` carry secrets —
    shared by the ``status``/``list --json`` value-redaction tests. Includes a
    benign value (``NODE_ENV`` / ``X-Trace``) to pin that *all* values are
    masked, and a ``Cookie`` header a key/value secret classifier would miss."""
    return {
        "enabled": True,
        "upstream_servers": {
            "gh": {
                "prefix": "gh",
                "transport": "stdio",
                "command": "npx",
                "env": {"GITHUB_TOKEN": "ghp_active_secret", "NODE_ENV": "production"},
            },
            "remote": {
                "prefix": "rm",
                "transport": "sse",
                "url": "https://example.test/mcp",
                "headers": {
                    "Authorization": "Bearer aaa.bbb.ccc",
                    "Cookie": "sessionid=xyz; csrftoken=qq",
                    "X-Trace": "ok",
                },
            },
        },
    }


# ── version command ─────────────────────────────────────────────────────


class TestVersion:
    def test_prints_package_version(self, runner):
        result = runner.invoke(cli, ["version"])
        assert result.exit_code == 0
        assert "memtomem-stm" in result.output
        assert result.output.strip().startswith("memtomem-stm ")

    def test_version_flag_matches_subcommand(self, runner):
        """``--version`` is the idiomatic Click entry point; the subcommand
        predates it. Both must emit the identical line so scripts that grep
        the version don't care which they invoke (CHANGELOG keeps the
        subcommand for compatibility)."""
        flag = runner.invoke(cli, ["--version"])
        sub = runner.invoke(cli, ["version"])
        assert flag.exit_code == 0
        assert sub.exit_code == 0
        assert flag.output.strip() == sub.output.strip()


# ── bare invocation dispatch (#260) ─────────────────────────────────────


class TestBareInvocationDispatch:
    """Bare ``mms`` / ``memtomem-stm-proxy`` / ``memtomem-stm`` (no subcommand)
    must dispatch on stdin: a TTY prints help so an interactive user discovers
    the CLI, but a piped stdin (the MCP-client stdio case) boots the proxy
    MCP server. This lets any of the three entry points be registered
    interchangeably in an MCP client config — closing the surprise from #260
    where only ``memtomem-stm`` worked as a registration target."""

    def test_bare_with_tty_prints_help(self, runner, monkeypatch):
        monkeypatch.setattr("memtomem_stm.cli.proxy._stdin_is_tty", lambda: True)
        result = runner.invoke(cli, [])
        assert result.exit_code == 0
        assert "proxy gateway management" in result.output
        # Help body should list the subcommands so users can discover them.
        assert "Commands:" in result.output

    def test_bare_with_pipe_dispatches_to_mcp_server(self, runner, monkeypatch):
        called: list[bool] = []

        def fake_server_main() -> None:
            called.append(True)

        monkeypatch.setattr("memtomem_stm.cli.proxy._stdin_is_tty", lambda: False)
        monkeypatch.setattr("memtomem_stm.server.main", fake_server_main)
        result = runner.invoke(cli, [])
        assert result.exit_code == 0
        assert called == [True], "non-TTY bare invocation must boot server.main"

    def test_subcommand_skips_dispatch(self, runner, monkeypatch):
        """``mms version`` (or any subcommand) must NOT trip the MCP-server
        dispatch even if stdin happens to be non-TTY (CI, pipes). The
        ``invoked_subcommand`` guard in the group callback enforces this."""

        def boom() -> None:
            raise AssertionError("server.main should not be called when a subcommand runs")

        monkeypatch.setattr("memtomem_stm.cli.proxy._stdin_is_tty", lambda: False)
        monkeypatch.setattr("memtomem_stm.server.main", boom)
        result = runner.invoke(cli, ["version"])
        assert result.exit_code == 0
        assert "memtomem-stm" in result.output

    def test_unknown_subcommand_does_not_dispatch_server(self, runner, monkeypatch):
        """An unknown positional (``mms doesnotexist``) under non-TTY stdin
        must NOT fall through to ``server.main``. Click raises ``UsageError``
        before the group callback runs, so the dispatch is skipped — but
        ``invoked_subcommand`` semantics are easy to misremember (set only
        for *known* subcommands? for any positional?), so pin the invariant
        here. Regression cost: a stray non-TTY user typo silently boots an
        MCP server instead of erroring."""

        def boom() -> None:
            raise AssertionError("server.main reached via an unknown-subcommand path")

        monkeypatch.setattr("memtomem_stm.cli.proxy._stdin_is_tty", lambda: False)
        monkeypatch.setattr("memtomem_stm.server.main", boom)
        result = runner.invoke(cli, ["doesnotexist"])
        assert result.exit_code != 0

    def test_version_flag_with_pipe_does_not_dispatch_server(self, runner, monkeypatch):
        """``mms --version`` under a piped stdin must short-circuit on the
        eager ``--version`` option, not boot the MCP server. Click's
        ``version_option`` is eager and exits before the group callback,
        so the dispatch never runs — but adding ``invoke_without_command=True``
        is exactly the kind of change that could shift evaluation order, so
        pin the contract. Regression cost: anyone scripting ``mms --version``
        for a quick install check would suddenly hang waiting for stdio
        JSON-RPC."""

        def boom() -> None:
            raise AssertionError("--version must short-circuit before dispatch")

        monkeypatch.setattr("memtomem_stm.cli.proxy._stdin_is_tty", lambda: False)
        monkeypatch.setattr("memtomem_stm.server.main", boom)
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert "memtomem-stm" in result.output


# ── style helpers / NO_COLOR contract ───────────────────────────────────


class TestStyleHelpers:
    """The style helpers are tiny but they enforce two contracts that CLI
    users rely on: (1) each signal uses a distinct SGR combo so a screen-
    reader / grep user can tell errors from warnings; (2) NO_COLOR disables
    everything per the https://no-color.org spec, including empty-string.

    Click 8.3 doesn't honor NO_COLOR on real TTYs, so we enforce it in the
    helpers. A regression here would silently re-break that promise."""

    def test_color_emits_expected_sgr(self, monkeypatch):
        monkeypatch.delenv("NO_COLOR", raising=False)
        from memtomem_stm.cli.proxy import _bad, _err, _hdr, _ok, _warn

        assert _err("X") == "\x1b[31m\x1b[1mX\x1b[0m"  # red + bold
        assert _bad("X") == "\x1b[31mX\x1b[0m"  # red only
        assert _warn("X") == "\x1b[33mX\x1b[0m"  # yellow
        assert _ok("X") == "\x1b[32mX\x1b[0m"  # green
        assert _hdr("X") == "\x1b[1mX\x1b[0m"  # bold only

    @pytest.mark.parametrize("value", ["1", "", "anything"])
    def test_no_color_any_value_disables(self, monkeypatch, value):
        """Per no-color.org: presence of NO_COLOR (any value, incl. empty)
        disables color."""
        monkeypatch.setenv("NO_COLOR", value)
        from memtomem_stm.cli.proxy import _bad, _err, _hdr, _ok, _warn

        for fn in (_err, _warn, _ok, _bad, _hdr):
            assert fn("X") == "X"


# ── _split_args tokenization (Windows backslash-safe) ───────────────────


class TestSplitArgs:
    """``_split_args`` must round-trip Windows paths supplied via ``--args``
    and the interactive prompt. POSIX-mode ``shlex.split`` (the previous
    implementation) consumed ``\\a``, ``\\t``, ``\\_`` etc. as escape
    sequences and emitted ``D:arepotests_x.py`` for
    ``D:\\a\\repo\\tests\\_x.py`` — the mangled string was then handed to
    ``asyncio.create_subprocess_exec`` as a (relative) script path,
    surfacing as ``[Errno 2] No such file`` on the windows-latest CI
    matrix added in #304.

    Tested against monkeypatched ``sys.platform`` so the Windows branch
    runs on POSIX runners too; the live Windows leg covers the real
    interpreter on top.
    """

    def test_posix_uses_shlex_split(self, monkeypatch):
        from memtomem_stm.cli.proxy import _split_args

        monkeypatch.setattr(sys, "platform", "linux")
        assert _split_args("/usr/bin/python script.py --flag x") == [
            "/usr/bin/python",
            "script.py",
            "--flag",
            "x",
        ]

    def test_windows_preserves_backslash_paths(self, monkeypatch):
        """The exact CI repro: a GitHub-Actions Windows-runner path under
        ``D:\\a\\<repo>\\<repo>\\tests\\_fake_memtomem_server.py`` must
        survive tokenization unmodified."""
        from memtomem_stm.cli.proxy import _split_args

        monkeypatch.setattr(sys, "platform", "win32")
        path = r"D:\a\memtomem-stm\memtomem-stm\tests\_fake_memtomem_server.py"
        assert _split_args(path) == [path]

    def test_windows_still_honors_quoted_whitespace(self, monkeypatch):
        from memtomem_stm.cli.proxy import _split_args

        monkeypatch.setattr(sys, "platform", "win32")
        assert _split_args(r'C:\bin\x.py --msg "hello world"') == [
            r"C:\bin\x.py",
            "--msg",
            "hello world",
        ]

    def test_windows_honors_single_quoted_whitespace(self, monkeypatch):
        """POSIX-style single quoting is preserved on Windows too — only
        the backslash-escape (``\\X``) is suppressed by ``escape=""``."""
        from memtomem_stm.cli.proxy import _split_args

        monkeypatch.setattr(sys, "platform", "win32")
        assert _split_args(r"C:\bin\x.py --msg 'hello world'") == [
            r"C:\bin\x.py",
            "--msg",
            "hello world",
        ]

    def test_windows_unclosed_quote_raises_valueerror(self, monkeypatch):
        """Match ``shlex.split``'s contract so the existing
        ``except ValueError`` blocks in ``add`` / ``init`` keep working."""
        from memtomem_stm.cli.proxy import _split_args

        monkeypatch.setattr(sys, "platform", "win32")
        with pytest.raises(ValueError):
            _split_args(r'C:\bin\x.py "open ended')

    def test_add_persists_unmangled_args_on_windows(self, runner, config, monkeypatch):
        """End-to-end: ``mms add --args <win path>`` must round-trip into
        the saved JSON config without backslash-escape damage."""
        monkeypatch.setattr(sys, "platform", "win32")
        win_path = r"D:\a\memtomem-stm\memtomem-stm\tests\_fake_memtomem_server.py"
        result = runner.invoke(
            cli,
            [
                "add",
                "fake",
                "--prefix",
                "fk",
                "--command",
                sys.executable,
                "--args",
                win_path,
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["fake"]["args"] == [win_path]


class TestShellJoin:
    """``_shell_join`` renders copy/paste command hints for the native shell.

    The win32 leg must neutralize cmd.exe metacharacters (``& | < > ^ ( )``)
    in addition to the MS-argv whitespace/quote rules — ``list2cmdline`` (the
    prior implementation) only did the latter, so a token like
    ``C:\\a&b\\cfg.json`` pasted into cmd.exe split the command at ``&``
    (#749). Tested against monkeypatched ``sys.platform`` so the Windows
    branch runs on POSIX runners too; ``TestShellJoinCmdRoundTrip`` covers the
    real interpreter on the windows-latest matrix.
    """

    def test_posix_leg_is_shlex_join(self, monkeypatch):
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "linux")
        args = ["mms", "doctor", "--config", "/a b/c&d.json"]
        assert _shell_join(args) == shlex.join(args)

    def test_win32_clean_argv_stays_unquoted(self, monkeypatch):
        """Regression guard vs #744: metachar-free tokens (incl. plain
        backslash paths) must render byte-for-byte unquoted — quoting only
        when needed keeps the doctor hint templates' ``<name>`` metavars
        readable."""
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert (
            _shell_join(["mms", "doctor", "--config", r"C:\cfg\x.json"])
            == r"mms doctor --config C:\cfg\x.json"
        )

    def test_win32_whitespace_path_matches_list2cmdline(self, monkeypatch):
        """Whitespace-only-special tokens keep the exact ``list2cmdline``
        output, including trailing-backslash doubling before the close
        quote."""
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join([r"C:\dir with space\stm_proxy.json"]) == (
            '"C:\\dir with space\\stm_proxy.json"'
        )
        assert _shell_join([r"C:\dir with space\\"]) == '"C:\\dir with space\\\\\\\\"'

    @pytest.mark.parametrize("meta", ["&", "|", "<", ">", "^", "(", ")"])
    def test_win32_metachar_path_is_quoted(self, monkeypatch, meta):
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        token = f"C:\\a{meta}b\\cfg.json"
        assert _shell_join([token]) == f'"{token}"'

    def test_win32_whitespace_plus_metachar(self, monkeypatch):
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join([r"C:\a & b\cfg.json"]) == '"C:\\a & b\\cfg.json"'

    def test_win32_embedded_quote_uses_double_quote_escape(self, monkeypatch):
        """Embedded ``"`` renders as ``""`` (not ``list2cmdline``'s ``\\"``)
        so cmd's quote parity is preserved and the following ``&`` stays
        protected; the modern ucrt argv parser reads ``""`` as one literal
        quote."""
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join(['he said "hi" & ran']) == '"he said ""hi"" & ran"'

    def test_win32_backslash_before_quote_is_doubled(self, monkeypatch):
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join(['a\\"b&c']) == '"a\\\\""b&c"'

    def test_win32_empty_token(self, monkeypatch):
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join([""]) == '""'

    def test_win32_env_pair_with_metachar_is_quoted(self, monkeypatch):
        """Register hints interpolate ``KEY=value`` env strings (proxy.py
        ``_emit_skip_hints``); a ``&`` in the value must be neutralized."""
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join(["KEY=a&b"]) == '"KEY=a&b"'

    def test_win32_percent_is_quoted_bang_passes_through(self, monkeypatch):
        """A ``%``-bearing token is quoted: quoting cannot stop ``%VAR%``
        expansion (it runs before quote processing) but it keeps a
        metacharacter in the *expanded value* from splitting the command
        (#749). ``!`` is left unquoted — it is inert unless ``cmd /v:on``, and
        there ``!VAR!`` expands even inside quotes, so quoting cannot help."""
        from memtomem_stm.cli.proxy import _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        assert _shell_join([r"C:\100%done\x"]) == '"C:\\100%done\\x"'
        assert _shell_join(["%USERNAME%"]) == '"%USERNAME%"'
        assert _shell_join(["a!b"]) == "a!b"

    @staticmethod
    def _argv_with_unsafe_char_at(pos: str, ch: str) -> list[str]:
        """A 3-token argv with ``ch`` embedded in the first/middle/last token —
        pins the ``any(...)`` contract so an ``args[-1]``-only check can't pass."""
        argv = ["where.exe", "-v", "target"]
        idx = {"first": 0, "middle": 1, "last": 2}[pos]
        argv[idx] = f"missing{ch}whoami"
        return argv

    @pytest.mark.parametrize("ch", ["\r", "\n", "\x00"])
    @pytest.mark.parametrize("pos", ["first", "middle", "last"])
    def test_win32_control_char_renders_nonexecutable_diagnostic(self, monkeypatch, ch, pos):
        """CR/LF/NUL cannot be neutralized by ``_cmd_quote``: a pasted newline
        submits the truncated prefix even inside a quoted span (#751), so the
        whole hint collapses to the non-executable diagnostic and the raw value
        (``whoami``, the injected second command) never survives into it. An
        unsafe char in *any* token position triggers it, not just the last."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join

        monkeypatch.setattr(sys, "platform", "win32")
        out = _shell_join(self._argv_with_unsafe_char_at(pos, ch))
        assert out == _HINT_UNRENDERABLE
        assert out.startswith("#")
        assert not (set(out) & {"\r", "\n", "\x00"})
        assert "whoami" not in out

    def test_paste_unsafe_chars_are_a_subset_of_the_display_class(self):
        """``_HINT_UNSAFE_CHARS`` no longer drives the guard — ``_disp_escapes``
        does — so pin that it stays a subset. If a future edit narrowed the
        display class below CR/LF/NUL, the paste-execution guard #751 exists for
        would silently disappear."""
        from memtomem_stm.cli.proxy import _HINT_UNSAFE_CHARS, _disp_escapes

        assert all(_disp_escapes(ch) for ch in _HINT_UNSAFE_CHARS)

    @pytest.mark.parametrize(
        "ch",
        # The same representative-per-subclass set ``TestDisp`` escapes.
        ["\x1b", "\x85", "\x9b", "\x7f", "\u2028", "\u2029", "\u202e", "\u2069", "\ud800"],
    )
    @pytest.mark.parametrize("pos", ["first", "middle", "last"])
    def test_display_hostile_char_renders_nonexecutable_diagnostic(self, monkeypatch, ch, pos):
        """A rendered command is terminal output before it is anything else, so
        the guard covers the whole display-hostile class, not only the CR/LF/NUL
        that break the paste (#754). Quoting is no defence here — it preserves
        an ESC or a BiDi override faithfully, which is precisely the problem —
        and escaping is not an option either, since the pasted command would
        then name a *different* server. So the command is refused, on both legs
        and in any token position."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join

        for platform in ("linux", "win32"):
            monkeypatch.setattr(sys, "platform", platform)
            out = _shell_join(self._argv_with_unsafe_char_at(pos, ch))
            assert out == _HINT_UNRENDERABLE
            assert ch not in out
            assert "whoami" not in out

    @pytest.mark.parametrize(
        "value",
        ["서버", "🚀", "👨\u200d👩\u200d👧", "naïve", "a\u200eb"],
    )
    def test_non_ascii_names_still_render_as_commands(self, monkeypatch, value):
        """The widened class must not start refusing legitimate names: CJK,
        emoji, ZWJ sequences and the plain LRM mark render a real command, not
        the diagnostic. Without this the #754 fix would have made `mms eject`
        unusable for exactly the users the issue said not to regress."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join

        monkeypatch.setattr(sys, "platform", "linux")
        out = _shell_join(["mms", "eject", "--", value])
        assert out != _HINT_UNRENDERABLE
        assert value in out

    @pytest.mark.parametrize("ch", ["\r", "\n", "\x00"])
    @pytest.mark.parametrize("pos", ["first", "middle", "last"])
    def test_posix_control_char_renders_nonexecutable_diagnostic(self, monkeypatch, ch, pos):
        """The guard is platform-uniform, not win32-only: ``shlex.join`` would
        single-quote a ``\\n`` into a technically-pasteable *multi-line* hint,
        but that shatters the one-line ``next:``/``run:`` rendering, and NUL is
        unrepresentable on every shell. So POSIX suppresses it identically, for
        an unsafe char in any token position."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join

        monkeypatch.setattr(sys, "platform", "linux")
        out = _shell_join(self._argv_with_unsafe_char_at(pos, ch))
        assert out == _HINT_UNRENDERABLE
        assert out.startswith("#")
        assert not (set(out) & {"\r", "\n", "\x00"})
        assert "whoami" not in out


@pytest.mark.skipif(sys.platform != "win32", reason="real cmd.exe + CRT argv semantics")
class TestShellJoinCmdRoundTrip:
    """Authoritative win32 leg: paste a rendered token through a real
    ``cmd.exe`` parse plus the child's CRT argv split and confirm it arrives
    intact. Runs only on the windows-latest CI matrix (#749)."""

    def _roundtrip(self, token: str) -> str:
        from memtomem_stm.cli.proxy import _shell_join

        inner = _shell_join([sys.executable, "-c", "import sys; print(sys.argv[1])", token])
        # Run as a single string so Python does no re-quoting; ``/s`` makes
        # cmd's wrapper-quote stripping deterministic (first/last quote only),
        # so ``inner`` is parsed verbatim.
        proc = subprocess.run(
            f'cmd.exe /d /s /c "{inner}"',
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        return proc.stdout.rstrip("\r\n")

    @pytest.mark.parametrize(
        "token",
        [
            r"C:\a&b\cfg.json",
            "a|b<c>d",
            "caret^tok",
            r"C:\a & b\x",
            'he said "hi" & ran',
            r"C:\100%done\x",
            # Backslash-run/quote UCRT edge cases (the most failure-prone for
            # the ``\\``-doubling + ``""`` escaping) — only a real cmd.exe plus
            # the child UCRT parser validate these independently of the spelling
            # pins in ``TestShellJoin``.
            'a\\"b&c',
            'a\\\\"b&c',
            "a&\\",
            'a\\"',
        ],
    )
    def test_token_survives_cmd_parse(self, token):
        assert self._roundtrip(token) == token

    def test_percent_var_expands_documented_policy(self, monkeypatch):
        """Pin the accepted residual: a *defined* ``%VAR%`` still expands even
        though the token is quoted. The token carries ``&`` so ``_cmd_quote``
        wraps it, yet ``%``-expansion (which runs before quote processing)
        still fires — exactly the case the ``%`` policy documents. This test
        must change if the ``%`` policy ever changes."""
        monkeypatch.setenv("MMS_749_PROBE", "oops")
        from memtomem_stm.cli.proxy import _shell_join

        assert _shell_join(["x&%MMS_749_PROBE%"]) == '"x&%MMS_749_PROBE%"'
        assert self._roundtrip("x&%MMS_749_PROBE%") == "x&oops"

    def test_percent_var_value_metachar_cannot_split_command(self, monkeypatch):
        """An all-``%VAR%`` token (no literal trigger char) is still quoted so
        a ``&`` *in the expanded value* stays inside one argv token and cannot
        run a second command. The expansion itself is the accepted residual;
        the command-splitting is what quoting closes (#749)."""
        monkeypatch.setenv("MMS_749_INJECT", "oops&echo INJECTED")
        from memtomem_stm.cli.proxy import _shell_join

        assert _shell_join(["%MMS_749_INJECT%"]) == '"%MMS_749_INJECT%"'
        # The child receives the whole expanded value as one argument; the
        # ``&`` is literal (no second command / "INJECTED" line).
        assert self._roundtrip("%MMS_749_INJECT%") == "oops&echo INJECTED"

    def test_diagnostic_paste_fails_when_no_hash_executable(self, tmp_path):
        """The ``#``-prefixed diagnostic (#751) is not a cmd.exe comment: with no
        ``#.{cmd,bat,exe}`` resolvable, cmd's command lookup fails, so the tail
        of a ``# ... && real-cmd`` compound hint is short-circuited and nothing
        runs. To pin exactly that — and exclude the documented *planted-``#``*
        residual — the child runs from an empty cwd AND with an emptied ``PATH``
        so the lookup provably cannot resolve (``echo`` is a cmd builtin and
        needs no PATH). A control-char token has no argv to recover, so we pin
        the fallback's paste behavior rather than round-tripping the token."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE

        # Clear PATH in the child so ``#`` cannot resolve to any executable;
        # keep the rest of the environment so cmd.exe itself still starts.
        env = {**os.environ, "PATH": ""}
        proc = subprocess.run(
            f'cmd.exe /d /s /c "{_HINT_UNRENDERABLE} && echo TAIL_RAN"',
            capture_output=True,
            text=True,
            cwd=tmp_path,  # empty dir: no ``#`` executable in cwd either
            env=env,
        )
        assert proc.returncode != 0  # ``#`` is genuinely unknown → nonzero
        assert "TAIL_RAN" not in proc.stdout  # ``&&`` tail short-circuited


class TestDisp:
    """``_disp`` escapes terminal-hostile characters in a config-derived value
    before it is interpolated into human-facing prose (#754).

    Same class as ``_shell_join``'s guard — ``_disp_escapes`` defines it for
    both — but a different strategy: a *runnable* argv is refused wholesale
    (#751/#752, widened by #754), while prose is escaped in place so the
    surrounding sentence still renders. Ordinary names — including CJK and
    emoji — must be returned unchanged, which is why ``repr()`` was rejected as
    the primitive.
    """

    @staticmethod
    def _package_imports(module) -> set[str]:
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(module))
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module and node.module != "__future__"
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        return {name for name in imported if name.startswith("memtomem_stm")}

    def test_the_leaf_stays_importable_without_the_cli_package(self):
        """``utils/display`` exists so every CLI module, and the proxy config
        loader below the CLI (#1147), can import it without a cycle (#760),
        which only holds while it imports nothing from the package. A single
        ``from memtomem_stm.cli.proxy import ...`` added here would restore the
        exact constraint that forced #758's function-local workaround, and would
        do it silently — ``proxy`` imports this module's siblings, so the cycle
        only bites the module that imports it *first*. ``cli/_display`` is the
        CLI's re-export and may import that leaf and nothing else.
        """
        from memtomem_stm.cli import _display
        from memtomem_stm.utils import display

        assert self._package_imports(display) == set()
        assert self._package_imports(_display) == {"memtomem_stm.utils.display"}

    def test_proxy_still_exports_the_names_it_defined(self):
        """``cli.proxy`` re-exports both names after the move, which is what
        keeps this file's own imports — and every other
        ``from memtomem_stm.cli.proxy import _disp`` — working unchanged."""
        from memtomem_stm.cli import _display
        from memtomem_stm.cli import proxy as proxy_mod

        assert proxy_mod._disp is _display._disp
        assert proxy_mod._disp_escapes is _display._disp_escapes

    @pytest.mark.parametrize(
        "value",
        [
            "gh",
            "my server",
            r"C:\a&b\cfg.json",
            "%USERNAME%",
            'he said "hi" & ran',
            "a'b",
            "~/.claude.json",
            "[stdio] npx -y pkg",
        ],
    )
    def test_identity_on_clean_input(self, value):
        """A value with nothing to escape is returned *as the same object* —
        pins the fast path and, with it, the byte-identical rendering of every
        ordinary name at the call sites (the property #750 established for
        ``_cmd_quote``)."""
        from memtomem_stm.cli.proxy import _disp

        assert _disp(value) is value

    @pytest.mark.parametrize(
        ("ch", "escaped"),
        [
            ("\x00", "\\u0000"),
            ("\n", "\\u000A"),
            ("\r", "\\u000D"),
            ("\x1b", "\\u001B"),  # ESC — the ANSI/CSI introducer
            ("\x7f", "\\u007F"),  # DEL
            ("\x85", "\\u0085"),  # C1 NEL: a line break to some terminals
            ("\x9b", "\\u009B"),  # C1 CSI: a one-byte escape-sequence intro
            ("\u2028", "\\u2028"),  # Zl LINE SEPARATOR
            ("\u2029", "\\u2029"),  # Zp PARAGRAPH SEPARATOR
            ("\u202e", "\\u202E"),  # Cf RLO, a bidirectional override
            ("\u2069", "\\u2069"),  # Cf PDI, an isolate terminator
            # Cs lone surrogate: ``_load`` reads the config as strict UTF-8, so
            # one arrives via a JSON ``\ud800`` escape in an ASCII file. It would
            # raise rather than render if encoded to the terminal.
            ("\ud800", "\\uD800"),
        ],
    )
    @pytest.mark.parametrize("pos", ["first", "middle", "last"])
    def test_escapes_hostile_chars(self, ch, escaped, pos):
        """One representative of every subclass in ``_disp_escapes``'s set —
        the cases below, which are chosen to cover it rather than to restate it
        — escapes in any position. The position axis rules out an early-return
        on the first character or a ``strip``-shaped implementation, which a
        leading/trailing-only test would pass. U+2028/U+2029 are in the class because they end a line for
        enough renderers to split the hint (Python's own ``str.splitlines``
        treats both as breaks); the repo's Markdown sanitizer already handles
        them, at surfacing/formatter.py."""
        from memtomem_stm.cli.proxy import _disp

        value = {"first": f"{ch}srv", "middle": f"sr{ch}v", "last": f"srv{ch}"}[pos]
        out = _disp(value)
        assert escaped in out
        assert ch not in out

    def test_escapes_bidi_overrides_but_keeps_marks(self):
        """The bidirectional controls escape — they can reorder a rendered line
        into a forged second ``Note:``. The plain LRM/RLM marks do not. They are
        not inert (under UAX #9 a mark's strong direction can change how
        *adjacent neutrals* resolve), but they cannot override a strong run or
        open a span, and they are what makes a legitimate RTL name render
        correctly — escaping them would regress the case #754 protects."""
        from memtomem_stm.cli.proxy import _disp

        assert _disp("srv\u202eevil") == "srv\\u202Eevil"
        assert _disp("srv\u2066evil") == "srv\\u2066evil"
        assert _disp("srv\u200e") == "srv\u200e"

    @pytest.mark.parametrize(
        "value",
        ["서버", "日本語", "🚀", "👨\u200d👩\u200d👧", "café", "naïve\ufe0f"],
    )
    def test_preserves_cjk_and_emoji(self, value):
        """The issue's hard requirement. This is why the character class is
        explicit codepoint ranges rather than ``unicodedata.category`` in
        ``{"Cc","Cf","Cs"}`` (the ``SurfacingFormatter._sanitize`` test): ``Cf``
        contains ZWJ, so that set would split the family emoji apart."""
        from memtomem_stm.cli.proxy import _disp

        assert _disp(value) is value

    def test_ansi_sequence_is_neutralized(self):
        """The issue's worst case: a name that repaints the terminal or forges
        a line. The digits and letters of the sequence survive as literal text
        — only the introducer is escaped, which is what makes it inert."""
        from memtomem_stm.cli.proxy import _disp

        out = _disp("\x1b[2J\x1b[31mFAKE Note:")
        assert "\x1b" not in out
        assert out == "\\u001B[2J\\u001B[31mFAKE Note:"

    def test_backslash_is_not_escaped(self):
        """Documented residual: ``_disp`` never touches ``\\``, so Windows paths
        stay readable and any backslash escape ``json.dumps`` already produced
        survives — at the cost of a non-injective encoding (a name containing
        the literal text ``\\u001B`` renders the same as one containing a real
        ESC). A display-only surface; not worth doubling every path
        separator."""
        from memtomem_stm.cli.proxy import _disp

        assert _disp(r"C:\srv\u001B") == r"C:\srv\u001B"


class TestFormatCandidateDetail:
    """``_format_candidate_detail`` renders *another client's* config into a
    terminal cell — a preview list, the picker title, a prune row — so it
    escapes its own result once rather than leaving six call sites to
    remember (#755). Pinned here because the questionary picker, one of
    those callers, has no CliRunner-drivable path."""

    def test_stdio_command_and_args_are_escaped(self):
        from memtomem_stm.cli.proxy import _format_candidate_detail

        out = _format_candidate_detail(
            {"transport": "stdio", "command": "np\rx", "args": ["-y", "pk\x1bg"]}
        )
        assert out == "[stdio] np\\u000Dx -y pk\\u001Bg"

    def test_url_and_transport_label_are_escaped(self):
        from memtomem_stm.cli.proxy import _format_candidate_detail

        out = _format_candidate_detail({"transport": "s\rse", "url": "https://x/m\rcp"})
        assert out == "[s\\u000Dse] https://x/m\\u000Dcp"

    def test_ordinary_entry_renders_unchanged(self):
        """The escaping must be invisible on every real candidate — CJK and
        emoji included, since discovered configs routinely carry them."""
        from memtomem_stm.cli.proxy import _format_candidate_detail

        entry = {"transport": "stdio", "command": "npx", "args": ["-y", "@서버/mcp-🚀"]}
        assert _format_candidate_detail(entry) == "[stdio] npx -y @서버/mcp-🚀"


# ── _load / config-corruption paths ──────────────────────────────────────


class TestConfigLoad:
    def test_status_handles_missing_config_gracefully(self, runner, config):
        """No config file → friendly hint, no crash."""
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Config not found" in result.output
        assert "mms add" in result.output

    def test_corrupt_json_surfaces_error_not_silent(self, runner, config):
        """Malformed JSON must fail with a message, not return a default dict."""
        config.write_text("{this is not: json", encoding="utf-8")
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "Failed to parse" in result.output

    @pytest.mark.parametrize(
        "payload,expected_type",
        [("[]", "list"), ("null", "NoneType"), ('"oops"', "str"), ("42", "int")],
    )
    def test_rejects_non_dict_top_level(self, runner, config, payload, expected_type):
        """Valid JSON that isn't an object (list/null/string/int) used to crash the
        CLI with an AttributeError traceback. Guard surfaces a clean error."""
        config.write_text(payload, encoding="utf-8")
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "top-level must be a JSON object" in result.output
        assert expected_type in result.output

    def test_rejects_non_dict_upstream_servers(self, runner, config):
        """`upstream_servers` must be a dict — a list/string here would crash
        downstream iteration with an AttributeError traceback."""
        config.write_text(json.dumps({"upstream_servers": "oops"}), encoding="utf-8")
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "'upstream_servers' must be an object" in result.output

    def test_list_missing_config(self, runner, config):
        """Missing file → ``list`` distinguishes from empty-config (#221)
        so users troubleshooting wrong --config paths get a clear hint."""
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Config not found" in result.output
        assert "mms add" in result.output
        assert "No upstream servers configured" not in result.output

    def test_list_empty_config(self, runner, config):
        """Empty (but present) config → ``list`` prints the empty-state
        message — distinct from the missing-config branch above."""
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "No upstream servers configured" in result.output
        assert "mms add" in result.output
        assert "Config not found" not in result.output

    def test_list_empty_config_hint_withheld_on_invalid_proxy_env(
        self, runner, config, monkeypatch
    ):
        """An invalid ``MEMTOMEM_STM_PROXY`` leaves the runtime configuration
        invalid, so registering an upstream is not the fix and ``list`` must
        not suggest it."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", "[]")
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "No upstream servers configured" in result.output
        assert "mms add" not in result.output

    def test_list_json_missing_config(self, runner, config):
        """``list --json`` already returned ``config_not_found`` since #220;
        pin it here next to the new text-path test for symmetry."""
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["error"] == "config_not_found"
        assert str(config) in data["path"]

    def test_list_warns_on_schema_invalid_config(self, runner, config):
        """A schema-invalid config makes a running server ignore the whole
        file, so this table shows servers that are NOT being proxied.
        ``status`` has warned since #611; ``list`` used to render silently,
        and it is the one command users run to see their servers.

        (A *structurally* broken config — ``upstream_servers`` that is not an
        object — never reaches here: ``_load`` exits 1 naming the field.)"""
        config.write_text(
            json.dumps({"enabled": "yes-please", "upstream_servers": {}}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "fails validation" in result.output
        assert "falls back to env/defaults" in result.output
        assert "No upstream servers configured" in result.output
        assert "mms add" not in result.output

    def test_list_stays_silent_when_env_overrides_fix_the_file(self, runner, config, monkeypatch):
        """The warning claims what a *running server* does, so it has to be
        computed the way the server composes its config: env over file. The
        exact file below warns when validated alone; with the env var set the
        server starts fine, `status` and `health` say nothing, and `list` must
        agree with them rather than raise a false alarm."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
        config.write_text(
            json.dumps({"enabled": "yes-please", "upstream_servers": {}}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "fails validation" not in result.output
        assert "mms add" in result.output

        # Positive control: the same file without the override still warns,
        # so the assertion above is about the overlay and not about the
        # fixture having quietly become valid.
        monkeypatch.delenv("MEMTOMEM_STM_PROXY__ENABLED")
        assert "fails validation" in runner.invoke(cli, ["list", *_cfg_args(config)]).output

    def test_list_json_config_valid_follows_the_env_overlay(self, runner, config, monkeypatch):
        """`config_valid` is the same verdict as the text warning — the JSON
        path must not keep the file-only answer the text path dropped."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
        config.write_text(
            json.dumps({"enabled": "yes-please", "upstream_servers": {}}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is True
        assert data["config_error"] is None

    def test_list_json_flags_schema_invalid_config(self, runner, config):
        config.write_text(
            json.dumps(
                {
                    "enabled": "yes-please",
                    "upstream_servers": {"a": {"prefix": "a", "command": "a"}},
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is False
        assert "enabled" in data["config_error"]
        assert "a" in data["servers"]

    def test_list_json_valid_config_reports_valid(self, runner, config):
        config.write_text(
            json.dumps({"upstream_servers": {"a": {"prefix": "a", "command": "a"}}}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is True
        assert data["config_error"] is None


# ── status command ───────────────────────────────────────────────────────


class TestStatus:
    def test_shows_config_path_and_enabled_state(self, runner, config):
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert str(config) in result.output
        assert "Enabled: yes" in result.output
        assert "Servers: 0" in result.output

    def test_json_output(self, runner, config):
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "fs": {"prefix": "fs", "command": "uvx", "args": ["mcp-server-fs"]},
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["enabled"] is True
        assert "fs" in data["servers"]
        assert str(config) in data["config_path"]
        # #614 additive keys — the full `servers` map above stays (scripted
        # consumers + the redaction pins depend on it); the counts let
        # callers match the human summary without re-deriving the pruned
        # predicate.
        assert data["server_count"] == 1
        assert data["pruned_count"] == 0
        assert data["tuning"]["sample_threshold"] == 5

    def test_tuning_ready_hint_points_to_preview(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setattr(
            proxy_mod,
            "_tuning_readiness",
            lambda data: {
                "available": True,
                "ready": True,
                "sample_threshold": 5,
                "tools": [{"server": "docs", "tool": "search", "calls": 7}],
            },
        )

        result = runner.invoke(cli, ["status", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        # The count is over every retained row and `mms tune` reads a window,
        # so the line names both instead of promising recommendations.
        assert (
            "Tuning : 1 tool(s) have 5+ retained samples; `mms tune` previews the last 24h "
            "(a larger --since-hours widens it)"
        ) in result.output.splitlines()
        assert "ready for" not in result.output

    def test_tuning_readiness_ignores_malformed_summary_rows(self, monkeypatch):
        """A summary row missing a key must be filtered, not crash ``status``."""
        from memtomem_stm.cli.proxy import _tuning_readiness
        from memtomem_stm.proxy import metrics_store

        monkeypatch.setattr(
            metrics_store,
            "read_compression_summary",
            lambda db_path, tool=None, source=None: {
                "available": True,
                "by_tool": [
                    {"tool": "no-server-key", "tuner_calls": 9},
                    {"server": "docs", "tool": "search", "tuner_calls": 7},
                    "not-a-dict",
                    {"server": "docs", "tool": "stringy", "tuner_calls": "7"},
                ],
            },
        )

        readiness = _tuning_readiness(self._runtime({"enabled": True, "upstream_servers": {}}))

        assert readiness["ready"] is True
        assert readiness["tools"] == [{"server": "docs", "tool": "search", "calls": 7}]

    def test_tuning_readiness_skips_annotated_bypass_rows(self, tmp_path):
        """Rows the tuner's profiles drop (#1122) do not count toward readiness."""
        from memtomem_stm.cli.proxy import _tuning_readiness
        from memtomem_stm.proxy.metrics import CallMetrics
        from memtomem_stm.proxy.metrics_store import MetricsStore

        db_path = tmp_path / "metrics.db"
        store = MetricsStore(db_path)
        store.initialize()
        try:
            for server, compressed, bypassed in (("mixed", 4, 3), ("annotated", 0, 6)):
                for _ in range(compressed):
                    store.record(
                        CallMetrics(server=server, tool="t", original_chars=9, compressed_chars=3)
                    )
                for _ in range(bypassed):
                    store.record(
                        CallMetrics(
                            server=server,
                            tool="t",
                            original_chars=9,
                            compressed_chars=9,
                            compression_strategy="none→metadata_bypass",
                        )
                    )
            for _ in range(5):
                store.record(
                    CallMetrics(server="ready", tool="t", original_chars=9, compressed_chars=3)
                )
        finally:
            store.close()

        readiness = _tuning_readiness(
            self._runtime(
                {"enabled": True, "upstream_servers": {}, "metrics": {"db_path": str(db_path)}}
            )
        )

        assert readiness["tools"] == [{"server": "ready", "tool": "t", "calls": 5}]

    @staticmethod
    def _runtime(data: dict, **fields):
        from memtomem_stm.cli.proxy import _RuntimeProxyRead
        from memtomem_stm.proxy.config import ProxyConfig

        return _RuntimeProxyRead(ProxyConfig.model_validate(data), None, frozenset(), **fields)

    @staticmethod
    def _metrics_db(path: Path, calls: int) -> Path:
        from memtomem_stm.proxy.metrics import CallMetrics
        from memtomem_stm.proxy.metrics_store import MetricsStore

        store = MetricsStore(path)
        store.initialize()
        try:
            for _ in range(calls):
                store.record(
                    CallMetrics(server="docs", tool="search", original_chars=9, compressed_chars=3)
                )
        finally:
            store.close()
        return path

    @pytest.mark.parametrize("env_has_samples", [True, False])
    def test_tuning_hint_counts_the_database_the_environment_names(
        self, runner, config, tmp_path, monkeypatch, env_has_samples
    ):
        """``mms tune`` reads the database named once the environment is
        applied; the hint read the one the file names, so it promised samples
        ``mms tune`` did not have, or stayed silent when it had them (#1863)."""
        full = self._metrics_db(tmp_path / "full.db", 6)
        empty = self._metrics_db(tmp_path / "empty.db", 0)
        in_file, in_env = (empty, full) if env_has_samples else (full, empty)
        config.write_text(
            json.dumps(
                {"enabled": True, "upstream_servers": {}, "metrics": {"db_path": str(in_file)}}
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__METRICS__DB_PATH", str(in_env))

        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        tuning = json.loads(result.stdout)["tuning"]
        expected = [{"server": "docs", "tool": "search", "calls": 6}] if env_has_samples else []
        assert tuning["tools"] == expected
        assert tuning["ready"] is env_has_samples
        assert tuning["available"] is True

    def test_tuning_hint_follows_an_override_that_repairs_or_breaks_the_config(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The load ``mms tune`` makes decides, not the file as written: an
        override can repair a field the file has wrong, or break a valid one."""
        full = self._metrics_db(tmp_path / "full.db", 6)
        ready = [{"server": "docs", "tool": "search", "calls": 6}]

        def tuning(max_history_in_file: int, max_history_in_env: str) -> dict:
            metrics = {"db_path": str(full), "max_history": max_history_in_file}
            config.write_text(
                json.dumps({"enabled": True, "upstream_servers": {}, "metrics": metrics}),
                encoding="utf-8",
            )
            monkeypatch.setenv("MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY", max_history_in_env)
            result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
            assert result.exit_code == 0, result.output
            return json.loads(result.stdout)["tuning"]

        repaired = tuning(0, "1000")
        assert (repaired["available"], repaired["tools"]) == (True, ready)
        broken = tuning(1000, "0")
        assert (broken["available"], broken["tools"]) == (False, [])
        # Positive control: the valid file alone counts the same database.
        monkeypatch.delenv("MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY")
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert json.loads(result.stdout)["tuning"]["tools"] == ready

    def test_tuning_hint_counts_nothing_without_a_runtime_config(self, tmp_path):
        """``mms tune`` refuses a config that fails its load, so the hint
        does not count the database a fallback config names."""
        from memtomem_stm.cli.proxy import _RuntimeProxyRead, _tuning_readiness

        full = self._metrics_db(tmp_path / "full.db", 6)
        data = {"enabled": True, "upstream_servers": {}, "metrics": {"db_path": str(full)}}
        unavailable = {"available": False, "ready": False, "sample_threshold": 5, "tools": []}

        assert _tuning_readiness(self._runtime(data))["ready"] is True
        assert _tuning_readiness(self._runtime(data, file_fallback=True)) == unavailable
        assert _tuning_readiness(_RuntimeProxyRead(None, "invalid", frozenset())) == unavailable
        errored = _RuntimeProxyRead(self._runtime(data).config, "invalid", frozenset())
        assert _tuning_readiness(errored) == unavailable

    def test_json_missing_config(self, runner, config):
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["error"] == "config_not_found"

    def test_valid_json_invalid_schema_warns_exit_zero(self, runner, config):
        """#611: valid JSON that fails model validation is exactly what a
        running server silently degrades on — ``status`` must warn (but stay
        exit 0; strictness lives in ``mms config validate``)."""
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "a": {"prefix": "dup", "command": "a"},
                        "b": {"prefix": "dup", "command": "b"},
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "fails validation" in result.output
        assert "falls back to env/defaults" in result.output

    def test_valid_json_invalid_schema_flagged_in_json(self, runner, config):
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "a": {"prefix": "dup", "command": "a"},
                        "b": {"prefix": "dup", "command": "b"},
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is False
        assert "value_error" in data["config_error"]
        assert "dup" not in data["config_error"]

    def test_valid_config_marked_valid_in_json(self, runner, config):
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is True
        assert data["config_error"] is None

    def test_env_override_can_repair_invalid_file_for_runtime_validation(
        self, runner, config, monkeypatch
    ):
        """The server validates env > file, so status must not claim that it
        discarded a file whose invalid value is repaired by an env override."""
        config.write_text(
            json.dumps(
                {
                    "enabled": "not-a-boolean",
                    "upstream_servers": {
                        "fs": {"prefix": "fs", "command": "uvx", "args": ["mcp-server-fs"]}
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")

        human_result = runner.invoke(cli, ["status", *_cfg_args(config)])
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])

        assert human_result.exit_code == 0, human_result.output
        assert "falls back to env/defaults" not in human_result.output
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["config_valid"] is True
        assert data["config_error"] is None
        assert "fs" in data["servers"]

    def test_json_redacts_origin_original(self, runner, config):
        """``origin.original`` is the verbatim host entry and may carry
        secrets — ``status --json`` must emit only the provenance summary
        plus ``has_original`` (#475)."""
        config.write_text(json.dumps(_config_with_origin()), encoding="utf-8")
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        origin = json.loads(result.output)["servers"]["gh"]["origin"]
        assert "original" not in origin
        assert origin["has_original"] is True
        assert "ghp_supersecret" not in result.output
        # Summary keys survive — scripts can still read provenance.
        assert origin["source"] == {"kind": "claude-user", "pruned": False}
        assert origin["duplicates"] == [{"kind": "claude-desktop", "pruned": False}]
        assert origin["imported_at"] == "2026-06-11T05:00:00Z"
        # Redaction is output-only: the config file keeps the original.
        on_disk = json.loads(config.read_text(encoding="utf-8"))
        assert on_disk["upstream_servers"]["gh"]["origin"]["original"]["env"] == {
            "GITHUB_TOKEN": "ghp_supersecret"
        }

    def test_json_redacts_active_env_and_headers(self, runner, config):
        """Active ``env`` / ``headers`` reach ``--json`` verbatim and get piped
        to logs, so their values must be masked (keys preserved). Redaction
        covers *all* values, including ones a secret classifier would miss
        (``Cookie``)."""
        config.write_text(json.dumps(_config_with_active_secrets()), encoding="utf-8")
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        servers = json.loads(result.output)["servers"]
        # env: keys kept, every value masked (secret and benign alike).
        assert servers["gh"]["env"] == {
            "GITHUB_TOKEN": REDACTED_DISPLAY,
            "NODE_ENV": REDACTED_DISPLAY,
        }
        # headers: keys kept, every value masked (incl. the Cookie a classifier misses).
        assert servers["remote"]["headers"] == {
            "Authorization": REDACTED_DISPLAY,
            "Cookie": REDACTED_DISPLAY,
            "X-Trace": REDACTED_DISPLAY,
        }
        # No secret material survives anywhere in the output stream.
        for secret in ("ghp_active_secret", "aaa.bbb.ccc", "sessionid=xyz"):
            assert secret not in result.output
        # Output-only: the config file keeps the real values.
        on_disk = json.loads(config.read_text(encoding="utf-8"))
        assert on_disk["upstream_servers"]["gh"]["env"]["GITHUB_TOKEN"] == "ghp_active_secret"
        assert (
            on_disk["upstream_servers"]["remote"]["headers"]["Authorization"]
            == "Bearer aaa.bbb.ccc"
        )

    def test_json_redacts_malformed_non_dict_env_headers(self, runner, config):
        """``--json`` reads raw config, not a validated model, so a hand-edited
        / corrupted entry can carry a non-dict ``env`` / ``headers`` (string,
        list, …). Those are still potentially secret-bearing and must not be
        emitted verbatim — they are replaced wholesale with the sentinel."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bd",
                            "command": "x",
                            "env": "GITHUB_TOKEN=ghp_strsecret",
                            "headers": ["Authorization: Bearer leaked"],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        servers = json.loads(result.output)["servers"]
        assert servers["bad"]["env"] == REDACTED_DISPLAY
        assert servers["bad"]["headers"] == REDACTED_DISPLAY
        for secret in ("ghp_strsecret", "Bearer leaked"):
            assert secret not in result.output

    def test_human_output_is_summary_without_server_rows(self, runner, config):
        """#614: status is the config summary; per-server rows moved to
        ``mms list``. Pins the removal — none of the old per-server
        fragments may reappear — and the pointer at the new home."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "fs": {
                            "prefix": "fs",
                            "transport": "stdio",
                            "command": "uvx",
                            "args": ["mcp-server-fs"],
                            "compression": "auto",
                            "max_result_chars": 8000,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Servers: 1" in result.output
        assert "mms list" in result.output
        assert "prefix=" not in result.output
        assert "compression=" not in result.output
        assert "surfacing=" not in result.output
        assert "uvx" not in result.output

    def test_servers_line_counts_host_pruned(self, runner, config):
        """The host-pruned suffix uses the same every-source predicate as
        the ``mms list`` ``*`` marker: fully-pruned entries count, an
        entry with an un-pruned duplicate does not."""

        def _entry(prefix: str, *, source_pruned: bool, dup_pruned: bool | None = None) -> dict:
            duplicates = (
                [] if dup_pruned is None else [{"kind": "claude-desktop", "pruned": dup_pruned}]
            )
            return {
                "prefix": prefix,
                "transport": "stdio",
                "command": "npx",
                "origin": {
                    "schema_version": 1,
                    "source": {"kind": "claude-user", "pruned": source_pruned},
                    "duplicates": duplicates,
                    "imported_at": "2026-06-11T00:00:00Z",
                    "original": {"command": "npx"},
                },
            }

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "gone": _entry("go", source_pruned=True),
                        "partial": _entry("pt", source_pruned=True, dup_pruned=False),
                        "manual": {"prefix": "mn", "command": "npx"},
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Servers: 3 (1 host-pruned)" in result.output
        data = json.loads(runner.invoke(cli, ["status", "--json", *_cfg_args(config)]).output)
        assert data["server_count"] == 3
        assert data["pruned_count"] == 1

    def test_no_pruned_suffix_when_nothing_pruned(self, runner, config):
        config.write_text(
            json.dumps(
                {"enabled": True, "upstream_servers": {"fs": {"prefix": "fs", "command": "x"}}}
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert "Servers: 1\n" in result.output

    def test_empty_config_points_at_add(self, runner, config):
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["status", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "mms add" in result.output
        assert "mms list" not in result.output


# ── list command ─────────────────────────────────────────────────────────


class TestListServers:
    def test_list_one_stdio_server(self, runner, config):
        runner.invoke(
            cli,
            ["add", "fs", "--prefix", "fs", "--command", "uvx", *_cfg_args(config)],
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "NAME" in result.output
        assert "fs" in result.output
        assert "stdio" in result.output
        assert "1 server(s) configured" in result.output

    def test_list_http_server_shows_url(self, runner, config):
        runner.invoke(
            cli,
            [
                "add",
                "remote",
                "--prefix",
                "rt",
                "--transport",
                "sse",
                "--url",
                "https://example.com/mcp",
                *_cfg_args(config),
            ],
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert "example.com/mcp" in result.output

    def test_list_streamable_http_row_aligns_with_header(self, runner, config):
        """``streamable_http`` (15 chars) used to overflow the TRANSPORT
        column and push COMPRESSION + COMMAND/URL out of alignment with
        the header. Pin the header/row column boundaries so the regression
        is caught — not just whether the URL appears.
        """
        runner.invoke(
            cli,
            [
                "add",
                "wide",
                "--prefix",
                "wd",
                "--transport",
                "streamable_http",
                "--url",
                "https://example.com/mcp",
                *_cfg_args(config),
            ],
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        lines = result.output.splitlines()
        # Header is the first non-empty styled line; the row immediately
        # follows the dashed separator.
        header = next(line for line in lines if "NAME" in line and "TRANSPORT" in line)
        row = next(line for line in lines if line.startswith("wide"))
        # The COMPRESSION column starts at the same offset on header
        # and row — drift used to put them several chars apart.
        assert header.index("COMPRESSION") == row.index("auto")
        # Same pin for the SURFACING column added in #614 ("on" is the
        # default — the flag is absent on this entry).
        assert row[header.index("SURFACING") :].startswith("on")
        # Same pin for the ORIGIN column added in #475 PR4 ("-" is the
        # no-provenance cell; this entry was added manually).
        assert row[header.index("ORIGIN")] == "-"

    def test_hostile_cell_escapes_without_disturbing_the_clean_row(self, runner, config):
        """A CR in any cell used to redraw the row over the one above it,
        so a single hand-edited entry could hide or forge every line of
        the table. Each cell is escaped inside its pad (#755) — and the
        clean row's columns must still land exactly where the header says,
        which is what pins that escaping is a no-op on ordinary names."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "clean": {"prefix": "cl", "command": "npx"},
                        "ev\ril": {"prefix": "ev", "command": "np\rx"},
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        lines = result.output.splitlines()
        header = next(line for line in lines if "NAME" in line and "TRANSPORT" in line)
        hostile = next(line for line in lines if line.startswith("ev\\u000Dil"))
        assert "np\\u000Dx" in hostile
        assert "\r" not in result.output

        clean = next(line for line in lines if line.startswith("clean"))
        assert header.index("COMPRESSION") == clean.index("auto")
        assert clean[header.index("SURFACING") :].startswith("on")
        assert clean[header.index("ORIGIN")] == "-"

    def test_lone_surrogate_name_renders_instead_of_crashing(self, runner, config):
        """A lone surrogate is the one member of the escape class that did
        more than garble the table: `"\\ud800"` is a legal JSON escape, so
        it loads fine and then cannot be encoded, and printing the row
        raised `UnicodeEncodeError` with no diagnosis. Escaping the cell
        removes it before the terminal write."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {"s\ud800v": {"prefix": "s", "command": "npx"}},
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert result.exception is None
        assert "s\\uD800v" in result.output

    def test_list_surfacing_column_shows_toggle(self, runner, config):
        """The SURFACING column is the per-server toggle's visible home
        (#614 — ``mms status`` no longer prints per-server rows): ``off``
        when ``surfacing_enabled`` is false, ``on`` when absent (default)."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "quiet": {"prefix": "q", "command": "npx", "surfacing_enabled": False},
                        "loud": {"prefix": "l", "command": "npx"},
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        lines = result.output.splitlines()
        header = next(line for line in lines if "SURFACING" in line)
        offset = header.index("SURFACING")
        quiet_row = next(line for line in lines if line.startswith("quiet"))
        loud_row = next(line for line in lines if line.startswith("loud"))
        assert quiet_row[offset:].startswith("off")
        assert loud_row[offset:].startswith("on")

    def test_list_origin_column_summarizes_provenance(self, runner, config):
        """The ORIGIN column shows the recorded source kind for imported
        entries, ``*`` when the host original was pruned, and ``-`` for
        entries without provenance (#475 PR4). The pruned legend points
        at ``mms eject``."""

        def _entry(prefix: str, kind: str, pruned: bool) -> dict:
            return {
                "prefix": prefix,
                "transport": "stdio",
                "command": "npx",
                "origin": {
                    "schema_version": 1,
                    "source": {"kind": kind, "pruned": pruned},
                    "duplicates": [],
                    "imported_at": "2026-06-11T00:00:00Z",
                    "original": {"command": "npx"},
                },
            }

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "manual": {"prefix": "mn", "command": "npx"},
                        "stm-only": _entry("so", "claude-user", pruned=True),
                        "dual": _entry("du", "claude-desktop", pruned=False),
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        lines = result.output.splitlines()
        header = next(line for line in lines if "NAME" in line and "ORIGIN" in line)
        names = ("manual", "stm-only", "dual")
        rows = {n: next(line for line in lines if line.startswith(n)) for n in names}
        assert "claude-user*" in rows["stm-only"]
        assert "claude-desktop" in rows["dual"]
        assert "claude-desktop*" not in rows["dual"]
        assert rows["manual"][header.index("ORIGIN")] == "-"
        assert "mms eject" in result.output

    def test_list_no_pruned_marker_when_unpruned_duplicate_remains(self, runner, config):
        """Partial prune (primary source pruned, duplicate source not) must
        NOT star the row: an un-pruned duplicate still registers the server,
        so 'exists only behind STM' would be false — and the marker would
        contradict ``mms remove``'s orphaning hint, which shares the same
        every-source predicate (codex R1)."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "partial": {
                            "prefix": "pa",
                            "command": "npx",
                            "origin": {
                                "schema_version": 1,
                                "source": {"kind": "claude-user", "pruned": True},
                                "duplicates": [{"kind": "claude-desktop", "pruned": False}],
                                "imported_at": "2026-06-11T00:00:00Z",
                                "original": {"command": "npx"},
                            },
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        row = next(line for line in result.output.splitlines() if line.startswith("partial"))
        assert "claude-user" in row
        assert "claude-user*" not in row
        assert "mms eject" not in result.output

    def test_list_origin_legend_absent_without_pruned_entries(self, runner, config):
        """The ``mms eject`` legend only appears when some row actually
        carries the pruned marker — an all-dual / all-manual table stays
        free of restore advice that doesn't apply."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "manual": {"prefix": "mn", "command": "npx"},
                        "dual": {
                            "prefix": "du",
                            "command": "npx",
                            "origin": {
                                "schema_version": 1,
                                "source": {"kind": "claude-user", "pruned": False},
                                "duplicates": [],
                                "imported_at": "2026-06-11T00:00:00Z",
                                "original": {"command": "npx"},
                            },
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "mms eject" not in result.output

    def test_json_output(self, runner, config):
        """``list --json`` mirrors ``status --json`` shape for scripting."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "fs": {"prefix": "fs", "command": "uvx", "args": ["mcp-server-fs"]},
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert "fs" in data["servers"]
        assert str(config) in data["config_path"]
        # ``enabled`` is proxy-wide state owned by ``status`` — its absence
        # here is intentional. Pinning it prevents a future copy-paste from
        # ``status --json`` silently widening the contract.
        assert "enabled" not in data

    def test_json_empty_config(self, runner, config):
        """Empty config → empty ``servers`` object, not text fallback."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["servers"] == {}

    def test_json_missing_config(self, runner, config):
        """Missing config → same ``{error, path}`` shape as ``status --json``."""
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["error"] == "config_not_found"
        assert str(config) in data["path"]

    def test_json_redacts_origin_original(self, runner, config):
        """Same redaction contract as ``status --json`` (#475) — entries
        without an origin pass through byte-identical."""
        config.write_text(json.dumps(_config_with_origin()), encoding="utf-8")
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        servers = json.loads(result.output)["servers"]
        assert "original" not in servers["gh"]["origin"]
        assert servers["gh"]["origin"]["has_original"] is True
        assert "ghp_supersecret" not in result.output
        assert servers["plain"] == {"prefix": "pl", "command": "uvx"}
        assert "origin" not in servers["plain"]

    @pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
    def test_deeply_nested_origin_original_is_listed(self, runner, config, as_json):
        """An ``origin.original`` nested past the serializer's depth limit (#1621).

        ``original`` is free-form, so validation accepts any depth, but pydantic's
        JSON-mode dump has a fixed limit. Dumping the validated entries for the
        table raised ``ValueError: Maximum serialization depth exceeded`` in both
        output modes. 300 levels is past that limit and well inside what the
        file reader decodes; the text is built as a string so nothing here
        recurses to write it.
        """
        depth = 300
        payload = _config_with_origin()
        payload["upstream_servers"]["gh"]["origin"]["original"] = "__DEEP__"
        deep = '{"a": ' * depth + "{}" + "}" * depth
        config.write_text(json.dumps(payload).replace('"__DEEP__"', deep), encoding="utf-8")

        args = ["list", *(["--json"] if as_json else []), *_cfg_args(config)]
        result = runner.invoke(cli, args)

        assert result.exception is None, repr(result.exception)
        assert result.exit_code == 0, result.output
        if as_json:
            data = json.loads(result.output)
            assert data["config_valid"] is True, data["config_error"]
            origin = data["servers"]["gh"]["origin"]
            assert "original" not in origin
            assert origin["has_original"] is True
            assert set(data["effective_servers"]) == {"gh", "plain"}
        else:
            rows = [line.split()[0] for line in result.output.splitlines() if line.strip()]
            assert "gh" in rows and "plain" in rows
            assert "claude-user" in result.output

    def test_json_redacts_active_env_and_headers(self, runner, config):
        """Same active-``env``/``headers`` value masking as ``status --json``."""
        config.write_text(json.dumps(_config_with_active_secrets()), encoding="utf-8")
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        servers = json.loads(result.output)["servers"]
        assert servers["gh"]["env"] == {
            "GITHUB_TOKEN": REDACTED_DISPLAY,
            "NODE_ENV": REDACTED_DISPLAY,
        }
        assert servers["remote"]["headers"] == {
            "Authorization": REDACTED_DISPLAY,
            "Cookie": REDACTED_DISPLAY,
            "X-Trace": REDACTED_DISPLAY,
        }
        for secret in ("ghp_active_secret", "aaa.bbb.ccc", "sessionid=xyz"):
            assert secret not in result.output


# ── add command — validation paths ───────────────────────────────────────


class TestAddValidation:
    def test_rejects_invalid_prefix_format(self, runner, config):
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", "1bad", "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "invalid prefix" in result.output

    def test_rejects_double_underscore_in_prefix(self, runner, config):
        """``__`` is the tool-namespace separator; user prefixes must not use it."""
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", "my__pref", "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "invalid prefix" in result.output

    def test_rejects_prefix_over_hard_budget(self, runner, config, monkeypatch):
        """#261: prefix length above ``prefix_hard_limit()`` (42 for the
        default 12-char client server name) guarantees overflow even for a
        1-char upstream tool name. Reject at ``add`` time so the user
        doesn't discover the silent drop only after registering the
        upstream and watching tools go missing."""
        monkeypatch.delenv("MMS_CLIENT_SERVER_NAME", raising=False)
        long_prefix = "a" * 43  # 1 over hard limit
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", long_prefix, "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "Error:" in result.output
        # Error names the offending length and the relevant max — both
        # are pulled from the helper, so this catches drift if either
        # the message template or the budget arithmetic changes.
        assert "is 43 chars" in result.output
        assert "max for client server name 'memtomem-stm' is 42" in result.output
        # Suggestions surface both fix paths the user can take.
        assert "Use a shorter --prefix" in result.output
        assert "Register STM as 'mms'" in result.output

    def test_warns_on_prefix_above_soft_threshold(self, runner, config, monkeypatch):
        """Above 21 chars but within hard budget: warn and proceed (it might
        be fine if all upstream tool names are short, but flag the risk)."""
        monkeypatch.delenv("MMS_CLIENT_SERVER_NAME", raising=False)
        warn_prefix = "a" * 22  # 1 over warn threshold, well under hard limit
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", warn_prefix, "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 0
        assert "Warning" in result.output
        assert "silently dropped" in result.output

    def test_silent_at_or_below_warn_threshold(self, runner, config, monkeypatch):
        """At 21 chars and below: the silent path. No warning noise on
        every routine ``add`` for typical short prefixes."""
        monkeypatch.delenv("MMS_CLIENT_SERVER_NAME", raising=False)
        ok_prefix = "a" * 21
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", ok_prefix, "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 0
        assert "silently dropped" not in result.output

    def test_hard_budget_loosens_when_client_server_name_short(self, runner, config, monkeypatch):
        """Setting ``MMS_CLIENT_SERVER_NAME=mms`` mirrors the recommended
        short-server-name registration in the client config — prefixes that
        would be rejected for the default 12-char server should now
        proceed (warn or pass)."""
        monkeypatch.setenv("MMS_CLIENT_SERVER_NAME", "mms")
        # Same 43-char prefix that gets hard-rejected with default server:
        prefix = "a" * 43  # hard limit becomes 51, so 43 is now under
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", prefix, "--command", "x", *_cfg_args(config)],
        )
        assert result.exit_code == 0  # passes — no longer a hard reject
        # Hard-reject message is gone (the user-visible signal of a real
        # negative — checking for the actual error template fragment, not
        # an arbitrary string that happens to be absent everywhere).
        assert "Error:" not in result.output
        assert "max for client server name" not in result.output
        # Should still warn since 43 > the (relaxed) warn threshold of 30.
        assert "Warning" in result.output

    def test_rejects_duplicate_server_name(self, runner, config):
        runner.invoke(
            cli,
            ["add", "fs", "--prefix", "fs", "--command", "x", *_cfg_args(config)],
        )
        result = runner.invoke(
            cli,
            ["add", "fs", "--prefix", "fs2", "--command", "y", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "already exists" in result.output

    def test_rejects_duplicate_prefix_without_writing(self, runner, config):
        """Duplicate prefix is a hard reject — the runtime validator refuses
        to load such a config, so `add` must not save one. The config file
        stays byte-identical."""
        runner.invoke(
            cli,
            ["add", "fs1", "--prefix", "fs", "--command", "x", *_cfg_args(config)],
        )
        before = config.read_bytes()
        result = runner.invoke(
            cli,
            ["add", "fs2", "--prefix", "fs", "--command", "y", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "Error:" in result.output
        assert "Duplicate upstream prefixes detected" in result.output
        # Both the colliding prefix and the existing server key are named.
        assert "'fs'" in result.output
        assert "fs1" in result.output
        assert config.read_bytes() == before

    def test_stdio_requires_command(self, runner, config):
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", "s", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "--command is required" in result.output

    def test_sse_requires_url(self, runner, config):
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", "s", "--transport", "sse", *_cfg_args(config)],
        )
        assert result.exit_code == 1
        assert "--url is required" in result.output

    def test_env_requires_kv_format(self, runner, config):
        """A pair without "=" is likely a stray credential pasted bare —
        the diagnostic must not echo it (stderr is piped to CI logs)."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--env",
                "ghp_supersecret",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "--env #1 must be KEY=VALUE" in result.output
        assert "ghp_supersecret" not in result.output

    def test_env_rejects_empty_key(self, runner, config):
        """`--env =VALUE` has an empty key; VALUE may be a credential, so
        the diagnostic names the argument position, never the raw pair."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--env",
                "A=b",
                "--env",
                "=ghp_supersecret",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "--env #2 key must be non-empty" in result.output
        assert "ghp_supersecret" not in result.output

    def test_env_invalid_json_shape_withholds_value(self, runner, config):
        """The --json error payload lands in scripts and CI logs — the
        malformed argument must not appear in stdout or stderr."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--env",
                "=ghp_supersecret",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "invalid_env"
        assert "ghp_supersecret" not in result.stdout
        assert "ghp_supersecret" not in result.stderr

    @pytest.mark.parametrize(
        "key",
        ["LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "NODE_OPTIONS"],
    )
    def test_env_blocks_dangerous_injection_keys(self, runner, config, key):
        """Security: these env vars can hijack spawned subprocesses.
        The block is the whole reason --env parsing exists as logic instead
        of a plain dict copy — a regression here would reopen an RCE vector."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--env",
                f"{key}=anything",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "blocked for security reasons" in result.output
        assert key in result.output

    def test_env_dangerous_key_check_is_case_insensitive(self, runner, config):
        """The check upper-cases the key — a lowercase variant must also block."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--env",
                "ld_preload=bad.so",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "blocked for security reasons" in result.output

    def test_header_requires_kv_format(self, runner, config):
        """A pair without "=" is likely a stray credential pasted bare —
        the diagnostic must not echo it (stderr and --json errors are piped
        to CI logs), unlike the --env diagnostics which name the pair."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--transport",
                "sse",
                "--url",
                "https://example.com/sse",
                "--header",
                "Bearer_ghp_supersecret",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "--header #1 must be KEY=VALUE" in result.output
        assert "ghp_supersecret" not in result.output

    def test_header_rejects_empty_key(self, runner, config):
        """`--header =VALUE` has an empty key; VALUE may be a credential, so
        the diagnostic names the argument position, never the raw pair."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--transport",
                "sse",
                "--url",
                "https://example.com/sse",
                "--header",
                "A=b",
                "--header",
                "=Bearer_ghp_supersecret",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "--header #2 key must be non-empty" in result.output
        assert "ghp_supersecret" not in result.output

    def test_header_allows_dangerous_env_names(self, runner, config):
        """Intentional asymmetry with ``--env``: ``_DANGEROUS_ENV_KEYS``
        guards env injection into spawned processes, while headers are HTTP
        request metadata that never touch a subprocess environment — a header
        literally named PATH or LD_PRELOAD is legal (contrast with
        ``test_env_blocks_dangerous_injection_keys``)."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--transport",
                "sse",
                "--url",
                "https://example.com/sse",
                "--header",
                "PATH=/x",
                "--header",
                "LD_PRELOAD=v",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["s"]["headers"] == {"PATH": "/x", "LD_PRELOAD": "v"}

    def test_header_rejected_for_stdio_transport(self, runner, config):
        """A header on a stdio entry would be silently ignored by the
        runtime — reject at registration time instead."""
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--header",
                "Authorization=Bearer t",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "--header requires an HTTP transport" in result.output
        # No partial entry written.
        if config.exists():
            data = json.loads(config.read_text(encoding="utf-8"))
            assert "s" not in data.get("upstream_servers", {})


class TestAtomicSave:
    """Direct exercises of ``_save``'s atomic-rename behaviour.

    A torn write would otherwise let the proxy's hot-reload watcher read
    a half-written JSON file (the previous ``Path.write_text`` path was
    truncate-then-write).
    """

    def test_write_mcp_json_failure_leaves_prior_contents(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # .mcp.json is re-read by Claude Code at project load; a failed write
        # must leave the previous contents intact, not truncated JSON (the
        # previous Path.write_text path was truncate-then-write).
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        mcp_path = tmp_path / ".mcp.json"
        prior = '{"mcpServers": {"existing": {"command": "keep-me"}}}\n'
        mcp_path.write_text(prior, encoding="utf-8")

        def boom(*_a, **_kw):
            raise OSError("simulated rename failure")

        monkeypatch.setattr("memtomem_stm.utils.fileio.os.replace", boom)
        with pytest.raises(OSError, match="simulated rename"):
            _write_mcp_json_for_stm(
                tmp_path, "memtomem-stm", [], proxy_config=tmp_path / "stm_proxy.json"
            )

        assert mcp_path.read_text(encoding="utf-8") == prior  # untouched
        assert list(tmp_path.glob(".mcp.json.*.tmp")) == []  # no temp litter

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_write_mcp_json_preserves_existing_mode(self, tmp_path: Path) -> None:
        # .mcp.json is a shared (non-secret) project file. The atomic helper's
        # mkstemp temp is 0600; without an explicit mode that would survive
        # the rename and silently drop group/other read access (codex catch).
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        mcp_path = tmp_path / ".mcp.json"
        mcp_path.write_text("{}", encoding="utf-8")
        mcp_path.chmod(0o644)
        _write_mcp_json_for_stm(
            tmp_path, "memtomem-stm", [], proxy_config=tmp_path / "stm_proxy.json"
        )
        assert (mcp_path.stat().st_mode & 0o777) == 0o644

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_desktop_remove_entry_preserves_existing_mode(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # Claude Desktop's config is the host's file: removing our entry
        # keeps whatever mode the user gave it, like the restore path does.
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps({"mcpServers": {"memtomem-stm": {"command": "mms"}}}), encoding="utf-8"
        )
        desktop_path.chmod(0o644)
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        removed = proxy_mod._desktop_json_remove_entry("memtomem-stm", {"command": "mms"})

        assert removed == (True, None)
        assert json.loads(desktop_path.read_text(encoding="utf-8")) == {"mcpServers": {}}
        assert (desktop_path.stat().st_mode & 0o777) == 0o644

    def test_desktop_remove_entry_refuses_a_non_utf8_file(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # Discovery reads an undecodable file as absent, so prune reaches this
        # writer only if the file changes after discovery; it still must not raise.
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        prefix = b'{"mcpServers": {"sk-live-prune-canary": '
        desktop_path.write_bytes(prefix + b"\xff}}")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        ok, err = proxy_mod._desktop_json_remove_entry("memtomem-stm", {"command": "mms"})

        assert (ok, err) == (
            False,
            f"{desktop_path} is not valid UTF-8 (byte offset {len(prefix)})",
        )
        assert desktop_path.read_bytes() == prefix + b"\xff}}"

    def test_desktop_remove_entry_refuses_decoder_recursion(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # Discovery skips a file the decoder cannot parse (#1273), so prune
        # reaches this branch only if the file changes after discovery (#1279).
        from memtomem_stm.cli import proxy as proxy_mod

        host_dir = tmp_path / "Claude"
        host_dir.mkdir()
        desktop_path = host_dir / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps({"mcpServers": {"demo": {"command": "x"}}}), encoding="utf-8"
        )
        before = desktop_path.read_bytes()
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)
        real_loads = json.loads

        def loads(text, *args, **kwargs):
            if text == before.decode():
                raise RecursionError("private-canary")
            return real_loads(text, *args, **kwargs)

        monkeypatch.setattr(proxy_mod.json, "loads", loads)

        result = proxy_mod._desktop_json_remove_entry("demo", {"command": "x"})

        assert result == (False, f"{desktop_path} is nested too deeply to parse")
        assert desktop_path.read_bytes() == before
        assert list(host_dir.iterdir()) == [desktop_path]

    def test_desktop_remove_entry_refuses_encoder_recursion(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from memtomem_stm.cli import proxy as proxy_mod

        host_dir = tmp_path / "Claude"
        host_dir.mkdir()
        desktop_path = host_dir / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps({"mcpServers": {"demo": {"command": "x"}}}), encoding="utf-8"
        )
        before = desktop_path.read_bytes()
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        def fail_encode(*args, **kwargs):
            raise RecursionError("private-canary")

        monkeypatch.setattr(proxy_mod, "_json_dumps", fail_encode)

        result = proxy_mod._desktop_json_remove_entry("demo", {"command": "x"})

        assert result == (False, f"{desktop_path} is nested too deeply to rewrite")
        assert desktop_path.read_bytes() == before
        assert list(host_dir.iterdir()) == [desktop_path]

    def test_desktop_remove_entry_handles_a_real_deep_sibling(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        # Interpreter-dependent coverage, not a pin of the fix: Python 3.12's
        # encoder fails at this depth and 3.13's does not (#1279, #1275).
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        raw = '{"mcpServers": {"demo": {"command": "x"}}, "deep": ' + "[" * 1500 + "]" * 1500 + "}"
        desktop_path.write_text(raw, encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        ok, err = proxy_mod._desktop_json_remove_entry("demo", {"command": "x"})

        if ok:
            assert json.loads(desktop_path.read_text(encoding="utf-8"))["mcpServers"] == {}
        else:
            assert err == f"{desktop_path} is nested too deeply to rewrite"
            assert desktop_path.read_text(encoding="utf-8") == raw

    @pytest.mark.parametrize("writer", ["remove", "set"])
    def test_json_host_writers_survive_a_failing_inspection(
        self, tmp_path: Path, monkeypatch, writer
    ) -> None:
        # ``Path.exists`` raised PermissionError from ``stat`` on 3.12/3.13
        # before the writers' handlers; only the read itself decides now.
        from memtomem_stm.cli import proxy as proxy_mod

        path = tmp_path / "host.json"
        path.write_text(json.dumps({"mcpServers": {"demo": {"command": "old"}}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: path)
        real_stat = Path.stat

        def fake_stat(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "Permission denied", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", fake_stat)

        if writer == "remove":
            result = proxy_mod._desktop_json_remove_entry("demo", {"command": "old"})
            expected: dict = {}
        else:
            result = proxy_mod._json_config_set_entry(
                path, "demo", {"command": "new"}, default_mode=0o600
            )
            expected = {"demo": {"command": "new"}}

        assert result == (True, None)
        assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"] == expected

    @pytest.mark.parametrize("writer", ["remove", "set"])
    def test_json_host_writers_treat_a_missing_file_as_before(
        self, tmp_path: Path, monkeypatch, writer
    ) -> None:
        from memtomem_stm.cli import proxy as proxy_mod

        path = tmp_path / "host.json"
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: path)

        if writer == "remove":
            removed = proxy_mod._desktop_json_remove_entry("demo", {"command": "x"})
            assert removed == (False, f"{path} not found")
            assert not path.exists()
        else:
            ok = proxy_mod._json_config_set_entry(
                path, "demo", {"command": "x"}, default_mode=0o600
            )
            assert ok == (True, None)
            assert json.loads(path.read_text(encoding="utf-8")) == {
                "mcpServers": {"demo": {"command": "x"}}
            }

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_write_mcp_json_new_file_gets_project_mode(self, tmp_path: Path) -> None:
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        _write_mcp_json_for_stm(
            tmp_path, "memtomem-stm", [], proxy_config=tmp_path / "stm_proxy.json"
        )
        assert ((tmp_path / ".mcp.json").stat().st_mode & 0o777) == 0o644

    def test_save_writes_payload_and_leaves_no_temp_file(self, tmp_path: Path) -> None:
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"
        _save(target, {"enabled": True, "upstream_servers": {}})

        assert target.exists()
        assert json.loads(target.read_text(encoding="utf-8")) == {
            "enabled": True,
            "upstream_servers": {},
        }
        # No leftover sibling temp files (mkstemp prefix matches target name)
        leftover = list(tmp_path.glob("stm_proxy.json.*.tmp"))
        assert leftover == []

    def test_save_overwrites_existing_atomically(self, tmp_path: Path) -> None:
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"
        target.write_text('{"enabled": false, "upstream_servers": {}}\n', encoding="utf-8")
        old_inode = target.stat().st_ino

        _save(target, {"enabled": True, "upstream_servers": {}})

        # Content updated
        assert json.loads(target.read_text(encoding="utf-8"))["enabled"] is True
        # On POSIX, atomic rename replaces the file (new inode); the old
        # inode is unlinked. Skip strict inode check on platforms where
        # this is not guaranteed (Windows), but assert content correctness
        # everywhere.
        if hasattr(os, "fsync"):  # POSIX
            new_inode = target.stat().st_ino
            assert new_inode != old_inode

    def test_save_cleans_up_temp_on_failure(self, tmp_path: Path, monkeypatch) -> None:
        """If ``os.replace`` fails, the sibling temp file must be removed."""
        from memtomem_stm.cli._write_lock import ConfigWriteError
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"

        def boom(*_a, **_kw):  # pragma: no cover - patched per test
            raise OSError("simulated rename failure")

        # ``_save`` was migrated to delegate to ``utils.fileio.atomic_write_text``;
        # the rename now happens there, so patch the helper's ``os.replace``.
        monkeypatch.setattr("memtomem_stm.utils.fileio.os.replace", boom)

        # ``_save`` folds the OSError into the error the CLI renders (#1176),
        # keeping it as the cause and never quoting its text.
        with pytest.raises(ConfigWriteError) as info:
            _save(target, {"enabled": True})
        assert str(info.value.__cause__) == "simulated rename failure"
        assert "simulated" not in str(info.value)

        leftover = list(tmp_path.glob("stm_proxy.json.*.tmp"))
        assert leftover == []
        assert not target.exists()  # original was never written


class TestWriteMcpJsonParseSafety:
    """Parse/shape failures must abort registration, never rewrite the file.

    The previous behavior swallowed ``JSONDecodeError``/``OSError``, fell back
    to ``{}``, and the subsequent (atomic) write then discarded every
    registration already present in ``.mcp.json``. Byte-identical comparison
    via ``read_bytes`` on purpose — text-level reads can hide e.g.
    trailing-newline rewrites.
    """

    @staticmethod
    def _write(target_dir: Path) -> Path:
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        return _write_mcp_json_for_stm(
            target_dir, "memtomem-stm", [], proxy_config=target_dir / "stm_proxy.json"
        )[0]

    def test_corrupt_json_aborts_and_leaves_bytes_untouched(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mcp_path = tmp_path / ".mcp.json"
        corrupt = b'{"mcpServers": {"existing": {"command": "keep-me"}}'  # missing brace
        mcp_path.write_bytes(corrupt)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        assert mcp_path.read_bytes() == corrupt
        err = capsys.readouterr().err
        assert "Failed to parse" in err
        assert "line 1" in err  # JSONDecodeError position surfaced
        assert "not modified" in err

    def test_invalid_utf8_aborts_and_leaves_bytes_untouched(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # UnicodeDecodeError is a ValueError, not an OSError — it must get the
        # same styled abort, not an unhandled traceback (codex catch, PR #653).
        mcp_path = tmp_path / ".mcp.json"
        prior = b'\xff\xfe{"mcpServers": {}}'
        mcp_path.write_bytes(prior)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        assert mcp_path.read_bytes() == prior
        assert "not valid UTF-8" in capsys.readouterr().err

    def test_top_level_non_dict_aborts_and_leaves_bytes_untouched(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mcp_path = tmp_path / ".mcp.json"
        prior = b'["valid json", "wrong shape"]'
        mcp_path.write_bytes(prior)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        assert mcp_path.read_bytes() == prior
        assert "top-level must be a JSON object" in capsys.readouterr().err

    def test_mcp_servers_non_dict_aborts_and_leaves_bytes_untouched(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mcp_path = tmp_path / ".mcp.json"
        prior = b'{"mcpServers": ["not", "a", "mapping"]}'
        mcp_path.write_bytes(prior)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        assert mcp_path.read_bytes() == prior
        assert "'mcpServers' must be an object" in capsys.readouterr().err

    def test_existing_stm_entry_non_dict_aborts_even_without_replace(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        mcp_path = tmp_path / ".mcp.json"
        prior = b'{"mcpServers":{"memtomem-stm":"invalid"}}'
        mcp_path.write_bytes(prior)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        assert mcp_path.read_bytes() == prior
        err = capsys.readouterr().err
        assert "'memtomem-stm' entry must be an object" in err
        assert "Remove the 'memtomem-stm' entry manually" in err

    def test_unreadable_file_aborts_without_write(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # Previously an OSError on read also fell back to {} and overwrote.
        mcp_path = tmp_path / ".mcp.json"
        prior = b'{"mcpServers": {"existing": {"command": "keep-me"}}}'
        mcp_path.write_bytes(prior)

        def boom(path: Path) -> str:
            raise OSError("simulated read failure")

        monkeypatch.setattr("memtomem_stm.cli.proxy.read_regular_text", boom)

        with pytest.raises(SystemExit) as excinfo:
            self._write(tmp_path)

        assert excinfo.value.code == 1
        monkeypatch.undo()
        assert mcp_path.read_bytes() == prior
        assert "Could not read" in capsys.readouterr().err

    def test_valid_file_merge_preserves_siblings_and_unknown_fields(self, tmp_path: Path) -> None:
        mcp_path = tmp_path / ".mcp.json"
        mcp_path.write_text(
            json.dumps(
                {
                    "mcpServers": {"existing": {"command": "keep-me"}},
                    "unknownTopLevel": {"custom": True},
                }
            ),
            encoding="utf-8",
        )

        self._write(tmp_path)

        data = json.loads(mcp_path.read_text(encoding="utf-8"))
        assert data["mcpServers"]["existing"] == {"command": "keep-me"}
        assert data["unknownTopLevel"] == {"custom": True}
        assert data["mcpServers"]["memtomem-stm"] == {"command": "memtomem-stm"}

    def test_existing_stm_entry_is_kept_byte_identical_without_replace(
        self, tmp_path: Path
    ) -> None:
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        mcp_path = tmp_path / ".mcp.json"
        prior = (
            '{"mcpServers":{"memtomem-stm":{"command":"legacy",'
            '"env":{"OPERATOR_FLAG":"keep"}}},"custom":true}\n'
        ).encode()
        mcp_path.write_bytes(prior)

        _write_mcp_json_for_stm(
            tmp_path,
            "/new/python",
            ["-m", "memtomem_stm"],
            {"MEMTOMEM_STM_SURFACING__USE_DAEMON": "true"},
            proxy_config=tmp_path / "stm_proxy.json",
        )

        assert mcp_path.read_bytes() == prior

    def test_explicit_refresh_preserves_unknown_fields_and_unrelated_env(
        self, tmp_path: Path
    ) -> None:
        from memtomem_stm.cli.proxy import _write_mcp_json_for_stm

        mcp_path = tmp_path / ".mcp.json"
        mcp_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "memtomem-stm": {
                            "command": "legacy",
                            "args": ["old"],
                            "env": {
                                "OPERATOR_FLAG": "keep",
                                "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS": "2",
                            },
                            "hostExtension": {"keep": True},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        _write_mcp_json_for_stm(
            tmp_path,
            "/new/python",
            ["-m", "memtomem_stm"],
            {
                "MEMTOMEM_STM_SURFACING__USE_DAEMON": "true",
                "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS": "12",
            },
            proxy_config=tmp_path / "stm_proxy.json",
            replace_existing=True,
        )

        entry = json.loads(mcp_path.read_text())["mcpServers"]["memtomem-stm"]
        assert entry["command"] == "/new/python"
        assert entry["args"] == ["-m", "memtomem_stm"]
        assert entry["hostExtension"] == {"keep": True}
        assert entry["env"] == {
            "OPERATOR_FLAG": "keep",
            "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS": "12",
            "MEMTOMEM_STM_SURFACING__USE_DAEMON": "true",
        }


class TestAddPersistence:
    def test_add_persists_full_entry(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "fs",
                "--prefix",
                "fs",
                "--command",
                "uvx",
                "--args",
                "mcp-server-fs --root /tmp",
                "--compression",
                "selective",
                "--max-chars",
                "4000",
                "--env",
                "FOO=bar",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0

        data = json.loads(config.read_text(encoding="utf-8"))
        srv = data["upstream_servers"]["fs"]
        assert srv["prefix"] == "fs"
        assert srv["command"] == "uvx"
        assert srv["args"] == ["mcp-server-fs", "--root", "/tmp"]
        assert srv["compression"] == "selective"
        assert srv["max_result_chars"] == 4000
        assert srv["env"] == {"FOO": "bar"}
        # Config file is chmod 0o600 (best-effort — skip on platforms that
        # don't support it; the CLI silently ignores the OSError).
        assert config.exists()

    def test_add_missing_config_writes_strict_cache_policy(self, runner, config):
        """`mms add` against a missing config file creates one — that fresh
        file must carry the same explicit strict policy as an init-generated
        config (the new-config template is path-independent)."""
        assert not config.exists()
        result = runner.invoke(
            cli,
            ["add", "fs", "--prefix", "fs", "--command", "uvx", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["cache"] == {"tool_annotation_policy": "strict"}

    def test_add_existing_config_without_policy_not_retro_migrated(self, runner, config):
        """`mms add` into an existing key-less config must NOT inject the
        strict policy — adopting it is the operator's call (the load-time
        advisory points them at it); add only appends the server entry."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(
            cli,
            ["add", "fs", "--prefix", "fs", "--command", "uvx", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "cache" not in data
        assert "fs" in data["upstream_servers"]

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    def test_add_persists_headers_for_http_transports(self, runner, config, transport):
        result = runner.invoke(
            cli,
            [
                "add",
                "api",
                "--prefix",
                "api",
                "--transport",
                transport,
                "--url",
                "https://example.com/mcp",
                "--header",
                "Authorization=Bearer abc",
                "--header",
                "X-Two=2=2",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        srv = data["upstream_servers"]["api"]
        assert srv["transport"] == transport
        # "2=2" pins split("=", 1): only the first "=" separates key/value.
        assert srv["headers"] == {"Authorization": "Bearer abc", "X-Two": "2=2"}

    def test_add_malformed_args_fails_cleanly(self, runner, config):
        """shlex can't parse unterminated quotes — must error, not crash."""
        result = runner.invoke(
            cli,
            [
                "add",
                "fs",
                "--prefix",
                "fs",
                "--command",
                "uvx",
                "--args",
                "--unterminated 'quote",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "malformed --args" in result.output


# ── add --validate (probe before save) ──────────────────────────────────


class TestAddValidate:
    """`add --validate` reuses the health probe to reject unreachable servers
    at config-write time. The contract is: probe fails → exit 1 and *no*
    entry written; probe succeeds → entry written and tool count reported."""

    def test_validate_unreachable_aborts_and_skips_write(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "bad",
                "--prefix",
                "bad",
                "--command",
                "__nonexistent_cmd_12345__",
                "--validate",
                "--timeout",
                "3",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert "validation failed" in result.output

        # Config file must not carry a partial entry.
        if config.exists():
            data = json.loads(config.read_text(encoding="utf-8"))
            assert "bad" not in data.get("upstream_servers", {})

    def test_probe_failure_escaped_in_text_but_raw_in_json(self, runner, config, monkeypatch):
        """One `msg` feeds both the printed error and the ``--json`` error
        text, so the escaping goes on the printed copy only (#755): the
        probe error is the upstream's failure text, which reaches the
        terminal before anything about this server was written."""
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {
                n: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="boom\rFAKE Validated:")
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        argv = ["add", "srv", "--prefix", "s", "--command", "x", "--validate", *_cfg_args(config)]

        result = runner.invoke(cli, argv)
        assert result.exit_code == 1
        assert "boom\\u000DFAKE Validated:" in result.output
        assert "\r" not in result.output

        result = runner.invoke(cli, [*argv, "--json"])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert "boom\rFAKE Validated:" in data["message"]

    def test_validate_success_writes_entry_with_tool_count(self, config):
        """Probe against the repo's fake MCP server — should report tool count.

        Runs via real subprocess rather than ``CliRunner`` because Click's
        runner replaces ``sys.stderr`` with a buffer that has no ``fileno()``,
        and the underlying MCP stdio client passes that stderr to a child
        ``asyncio.create_subprocess_exec`` call — which requires a real
        file descriptor. The live ``mms`` binary doesn't hit this."""
        import subprocess

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "add",
                "fake",
                "--prefix",
                "fk",
                "--command",
                sys.executable,
                "--args",
                str(_FAKE_SERVER),
                "--validate",
                "--timeout",
                "15",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert "Validated:" in proc.stdout
        assert "tool(s) reachable" in proc.stdout
        assert "Added server 'fake'" in proc.stdout

        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["fake"]["command"] == sys.executable

    def test_validate_flag_absent_skips_probe(self, runner, config):
        """Without --validate, a nonexistent command is accepted (probe opt-in)."""
        result = runner.invoke(
            cli,
            [
                "add",
                "lazy",
                "--prefix",
                "lz",
                "--command",
                "__nonexistent_cmd_12345__",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0
        assert "Validated" not in result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "lazy" in data["upstream_servers"]

    def test_validate_probe_receives_headers(self, runner, config, monkeypatch):
        """`add --header ... --validate` must probe with the same headers it
        is about to persist — otherwise a header-authenticated server fails
        validation for an entry that would work at runtime."""
        from memtomem_stm.cli import proxy as proxy_mod

        probe_calls: list[dict] = []

        async def fake_probe_servers(servers, timeout):
            probe_calls.append(dict(servers))
            return {n: _probe_ok(tools=1) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(
            cli,
            [
                "add",
                "api",
                "--prefix",
                "api",
                "--transport",
                "sse",
                "--url",
                "https://example.com/sse",
                "--header",
                "A=b",
                "--validate",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        assert len(probe_calls) == 1
        assert probe_calls[0]["api"]["headers"] == {"A": "b"}


class TestAddJson:
    """``mms add --json`` result summary (#614). Contract shared by all
    mutating ``--json`` modes: stdout carries exactly one JSON document
    (human diagnostics stay on stderr — asserted via ``result.stdout``,
    which Click ≥8.2 exposes separately from the teed ``output``), every
    payload has ``action``/``ok``, failures add ``error``/``message`` and
    keep the non-JSON path's exit code."""

    def test_success_shape_redacts_env_values(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "gh",
                "--prefix",
                "gh",
                "--command",
                "npx",
                "--env",
                "GITHUB_TOKEN=ghp_supersecret",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["action"] == "add" and data["ok"] is True
        assert data["name"] == "gh" and data["prefix"] == "gh"
        assert data["server"]["env"]["GITHUB_TOKEN"] == REDACTED_DISPLAY
        assert data["validated"] is False and data["tools_reachable"] is None
        assert data["warnings"] == []
        # The secret must not appear anywhere in the JSON document, while
        # the on-disk config still carries it verbatim.
        assert "ghp_supersecret" not in result.stdout
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert saved["upstream_servers"]["gh"]["env"]["GITHUB_TOKEN"] == "ghp_supersecret"

    def test_duplicate_name_error_shape(self, runner, config):
        runner.invoke(cli, ["add", "gh", "--prefix", "gh", "--command", "x", *_cfg_args(config)])
        result = runner.invoke(
            cli, ["add", "gh", "--prefix", "gh", "--command", "x", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["ok"] is False and data["error"] == "already_exists"
        # The human stderr line still prints (wording shared across modes).
        assert "already exists" in result.stderr

    def test_invalid_prefix_error_shape(self, runner, config):
        result = runner.invoke(
            cli, ["add", "s", "--prefix", "9bad", "--command", "x", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "invalid_prefix"

    def test_missing_command_error_shape(self, runner, config):
        result = runner.invoke(cli, ["add", "s", "--prefix", "s", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "stdio_requires_command"

    def test_success_shape_redacts_header_values(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "api",
                "--prefix",
                "api",
                "--transport",
                "sse",
                "--url",
                "https://example.com/sse",
                "--header",
                "Authorization=Bearer_ghp_supersecret",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["server"]["headers"]["Authorization"] == REDACTED_DISPLAY
        # The secret must not appear anywhere in the JSON document, while
        # the on-disk config still carries it verbatim.
        assert "ghp_supersecret" not in result.stdout
        saved = json.loads(config.read_text(encoding="utf-8"))
        headers = saved["upstream_servers"]["api"]["headers"]
        assert headers["Authorization"] == "Bearer_ghp_supersecret"

    def test_invalid_header_error_shape(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--transport",
                "sse",
                "--url",
                "https://x",
                "--header",
                "=Bearer_ghp_supersecret",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "invalid_header"
        # The malformed argument may BE a credential — neither the JSON
        # payload nor the human stderr line may carry it.
        assert "ghp_supersecret" not in result.stdout
        assert "ghp_supersecret" not in result.stderr

    def test_header_on_stdio_error_shape(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "s",
                "--prefix",
                "s",
                "--command",
                "x",
                "--header",
                "A=b",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "header_requires_http"

    def test_duplicate_prefix_error_shape_and_no_write(self, runner, config):
        runner.invoke(cli, ["add", "one", "--prefix", "fs", "--command", "x", *_cfg_args(config)])
        before = config.read_bytes()
        result = runner.invoke(
            cli, ["add", "two", "--prefix", "fs", "--command", "x", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["ok"] is False and data["error"] == "duplicate_prefix"
        # The human stderr line still prints (wording shared across modes).
        assert "Duplicate upstream prefixes detected" in result.stderr
        assert config.read_bytes() == before

    def test_warnings_land_in_payload_and_stderr(self, runner, config, monkeypatch):
        """Non-abort warnings (here: the long-prefix soft warning) print to
        stderr AND land in the ``warnings`` array."""
        monkeypatch.delenv("MMS_CLIENT_SERVER_NAME", raising=False)
        warn_prefix = "a" * 22  # 1 over warn threshold, well under hard limit
        result = runner.invoke(
            cli,
            ["add", "s", "--prefix", warn_prefix, "--command", "x", "--json", *_cfg_args(config)],
        )
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert any("silently dropped" in w for w in data["warnings"])
        assert "silently dropped" in result.stderr

    def test_from_clients_is_usage_error(self, runner, config):
        result = runner.invoke(cli, ["add", "--from-clients", "--json", *_cfg_args(config)])
        assert result.exit_code == 2
        assert "--json is not supported with --from-clients" in result.output

    def test_validate_failure_error_shape_and_no_write(self, runner, config):
        result = runner.invoke(
            cli,
            [
                "add",
                "bad",
                "--prefix",
                "bad",
                "--command",
                "__nonexistent_cmd_12345__",
                "--validate",
                "--timeout",
                "3",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "validation_failed"
        if config.exists():
            saved = json.loads(config.read_text(encoding="utf-8"))
            assert "bad" not in saved.get("upstream_servers", {})

    def test_validate_success_stdout_is_pure_json(self, config):
        """Progress lines (``Validating...`` / ``Validated:``) are suppressed
        in --json mode; ``tools_reachable`` carries the count instead. Real
        subprocess for the same fileno() reason as ``TestAddValidate``."""
        import subprocess

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "add",
                "fake",
                "--prefix",
                "fk",
                "--command",
                sys.executable,
                "--args",
                str(_FAKE_SERVER),
                "--validate",
                "--timeout",
                "15",
                "--json",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        data = json.loads(proc.stdout)  # any progress line would break the parse
        assert data["ok"] is True and data["validated"] is True
        assert isinstance(data["tools_reachable"], int) and data["tools_reachable"] >= 1
        assert "Validating" not in proc.stdout


# ── init command (guided setup) ─────────────────────────────────────────


@pytest.fixture
def no_discovery(monkeypatch):
    """Stub discovery to an empty list so manual-flow tests aren't
    contaminated by whatever MCP configs happen to exist on the host
    running the tests (dev machine, CI, etc.)."""
    from memtomem_stm.cli import proxy as proxy_mod

    monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [])


class TestInit:
    """`mms init` is an interactive wizard. Two entry points:

    * **Import flow:** if discovery finds servers registered in other MCP
      clients (Claude Code, Claude Desktop, ``.mcp.json``), the user picks
      from a numbered list and is only prompted for a prefix per pick.
    * **Manual flow:** discovery empty (or user picks ``none``) → falls
      back to free-form prompts (name → prefix → transport → command/url).

    Tests that only exercise the manual flow use the ``no_discovery``
    fixture to force an empty candidate list.

    The MCP-client registration step (``_run_mcp_integration``) is stubbed
    out here so existing tests don't shell out to ``claude`` on the test
    machine. Dedicated coverage for that flow lives in
    ``TestInitMcpRegistration`` / ``TestRegisterCommand``."""

    @pytest.fixture(autouse=True)
    def _stub_mcp_integration(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)

    def test_init_happy_path_stdio_no_validate(self, runner, config, no_discovery):
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output
        assert "Saved to:" in result.output
        raw = json.loads(config.read_text(encoding="utf-8"))
        assert "auto_index" not in raw
        assert "extraction" not in raw

        data = json.loads(config.read_text(encoding="utf-8"))
        srv = data["upstream_servers"]["filesystem"]
        assert srv["prefix"] == "fs"
        assert srv["transport"] == "stdio"
        assert srv["command"] == "npx"
        assert srv["args"] == ["-y", "@modelcontextprotocol/server-fs"]

    def test_init_writes_strict_cache_policy(self, runner, config, no_discovery):
        """New configs opt into the strict annotation policy explicitly; the
        schema default stays conservative for key-less legacy files. Raw JSON
        asserted AND round-tripped through the loader so a key the schema
        doesn't accept would fail here instead of looking applied on disk."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["cache"] == {"tool_annotation_policy": "strict"}

        from memtomem_stm.proxy.config import ProxyConfig

        loaded = ProxyConfig.load_from_file(config)
        assert loaded is not None
        assert loaded.cache.tool_annotation_policy == "strict"

    def test_init_demo_json_is_single_document(self, runner, config, no_discovery):
        result = runner.invoke(
            cli,
            [
                "init",
                "--demo",
                "--client",
                "skip",
                "--no-validate",
                "--lang",
                "en",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload == {
            "action": "init",
            "ok": True,
            "config_path": str(config.resolve()),
            "servers": ["demo"],
            "client": "skip",
            "plugin_bypass": None,
            "plugin_bypass_disables_unread": None,
            "codex_extra_servers": None,
        }

    def test_init_demo_json_never_prompts_and_validates_by_default(
        self, runner, config, no_discovery
    ):
        """--json with no --no-validate and no --lang must not read stdin:
        the validate confirm takes its default (yes) and the language preset
        defaults to 'en'. Before the fix this call hung on the invisible
        (stdout-captured) confirm, or died as a bare "Aborted!" on EOF."""
        result = runner.invoke(
            cli,
            ["init", "--demo", "--client", "skip", "--json", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["servers"] == ["demo"]
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "chars_per_token" not in data  # lang defaulted to 'en', no prompt

    def test_init_json_eof_at_prompt_still_renders_envelope(self, runner, config, no_discovery):
        """EOF at a wizard prompt under --json (here: the manual server-name
        prompt) must produce the JSON envelope, not Click's bare "Aborted!"
        with an empty stdout."""
        result = runner.invoke(
            cli, ["init", "--client", "skip", "--json", *_cfg_args(config)], input=""
        )
        assert result.exit_code != 0
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "setup_failed"
        assert "stdin ended" in payload["message"]

    def test_init_demo_eof_at_validate_confirm_validates_by_default(
        self, runner, config, no_discovery
    ):
        """Text mode, closed stdin: EOF at the validate confirm used to abort
        the whole wizard (exit 1, "Aborted!"). It now takes the default."""
        result = runner.invoke(
            cli,
            ["init", "--demo", "--client", "skip", "--lang", "en", *_cfg_args(config)],
            input="",
        )
        assert result.exit_code == 0, result.output
        assert "validating by default" in result.output
        assert "Saved to:" in result.output

    def test_init_demo_sigint_at_validate_confirm_aborts(self, runner, config, no_discovery):
        """Ctrl-C on piped stdin must cancel rather than masquerade as EOF."""

        class InterruptingInput(io.BytesIO):
            def read1(self, size=-1):  # noqa: ANN001, ANN202
                raise KeyboardInterrupt

        result = runner.invoke(
            cli,
            ["init", "--demo", "--client", "skip", "--lang", "en", *_cfg_args(config)],
            input=InterruptingInput(),
        )
        assert result.exit_code != 0
        assert not config.exists()

    @pytest.mark.parametrize(
        ("freshness", "expected_ttl"),
        [("live", 0), ("reuse", 86400)],
    )
    def test_init_freshness_preset_is_saved(
        self, runner, config, no_discovery, freshness, expected_ttl
    ):
        result = runner.invoke(
            cli,
            [
                "init",
                "--demo",
                "--client",
                "skip",
                "--no-validate",
                "--lang",
                "en",
                "--freshness",
                freshness,
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["cache"]["default_ttl_seconds"] == expected_ttl

    def test_init_resume_preserves_config_and_reenters_registration(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        original = {"enabled": True, "upstream_servers": {"kept": {"prefix": "k"}}}
        config.write_text(json.dumps(original), encoding="utf-8")
        calls: list[dict[str, object]] = []

        def fake_integration(*_args, **kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", fake_integration)
        result = runner.invoke(cli, ["init", "--resume", "--client", "skip", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text(encoding="utf-8")) == original
        assert calls == [
            {
                "client_mode": "skip",
                "config_path": config.resolve(),
                "replace_registration": False,
            }
        ]

    def test_resume_next_hint_is_shell_safe_for_whitespace_paths(
        self, runner, tmp_path, monkeypatch
    ):
        """The `Next: mms doctor --config <path>` hint printed by
        `init --resume` must survive paste-back when the config path
        contains whitespace. Round-trip the printed line through
        `shlex.split` and assert the exact argv (#743)."""
        from memtomem_stm.cli import proxy as proxy_mod

        cfg_dir = tmp_path / "dir with space"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"kept": {"prefix": "k"}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)

        result = runner.invoke(cli, ["init", "--resume", "--client", "skip", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        marker = "Next: "
        line = next(ln for ln in result.output.splitlines() if marker in ln)
        argv = shlex.split(line.split(marker, 1)[1])
        assert argv == ["mms", "doctor", "--config", str(config.resolve())]

    def test_resume_next_hint_quotes_cmd_metachar_path_on_win32(
        self, runner, tmp_path, monkeypatch
    ):
        """A config path containing ``&`` (legal on NTFS) must render the
        path as one quoted token in the win32 ``Next:`` hint, so pasting it
        into cmd.exe does not split the command at ``&`` (#749)."""
        from memtomem_stm.cli import proxy as proxy_mod

        cfg_dir = tmp_path / "a&b"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"kept": {"prefix": "k"}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)
        monkeypatch.setattr(sys, "platform", "win32")

        result = runner.invoke(cli, ["init", "--resume", "--client", "skip", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        marker = "Next: "
        line = next(ln for ln in result.output.splitlines() if marker in ln)
        assert f'"{config.resolve()}"' in line

    def test_init_save_unverified_acknowledgement_keeps_config(
        self, runner, config, no_discovery, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        async def failed_probe(servers, timeout):
            return {
                name: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="offline")
                for name in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", failed_probe)
        result = runner.invoke(
            cli,
            [
                "init",
                "--demo",
                "--client",
                "skip",
                "--lang",
                "en",
                "--save-unverified",
                *_cfg_args(config),
            ],
            input="y\n",
        )
        assert result.exit_code == 0, result.output
        assert config.exists()
        assert "--save-unverified acknowledged" in result.output

    def test_init_custom_config_registration_carries_explicit_path(
        self, runner, config, no_discovery
    ):
        # A non-default --config gets management hints and confirms that new
        # client registrations carry the explicit path in their environment.
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output
        assert "Manage this config:" in result.output
        assert "MEMTOMEM_STM_PROXY__CONFIG_PATH" in result.output
        assert "carry this config path" in result.output

    def test_init_aborts_if_config_exists(self, runner, config):
        """Init is for first-time setup only; `mms add` handles append."""
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["init", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "config already exists" in result.output
        assert "mms add" in result.output
        assert "mms list" in result.output

    def test_init_no_flag_aborts_on_the_env_named_config(self, runner, tmp_path, monkeypatch):
        """#848: with no ``--config`` typed, init targets the env-named file —
        that is the file the server reads, so the no-clobber guard must act on
        it. Before the fix the untyped Click default won and init walked past
        this existing config into the wizard."""
        set_home(monkeypatch, tmp_path / "home")
        env_config = tmp_path / "env_config.json"
        env_config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(env_config))

        result = runner.invoke(cli, ["init"])

        assert result.exit_code == 1, result.output
        assert "config already exists" in result.output
        assert str(env_config.resolve()) in result.output

    def test_init_invalid_prefix_reprompts(self, runner, config, no_discovery):
        """Bad prefix → re-ask instead of aborting; saves on the retry value."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="srv\n1bad\nfs\nstdio\ncmd\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "Invalid: must start with a letter" in result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["srv"]["prefix"] == "fs"

    def test_init_sse_transport_prompts_for_url(self, runner, config, no_discovery):
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="docs\ndocs\nsse\nhttps://docs.example.com/mcp\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        srv = data["upstream_servers"]["docs"]
        assert srv["transport"] == "sse"
        assert srv["url"] == "https://docs.example.com/mcp"
        assert "command" not in srv

    def test_init_validate_failure_still_saves_with_warning(self, config, tmp_path):
        """Validation is advisory: probe failure warns and continues (a flaky
        network shouldn't block setup). Uses a real subprocess to dodge
        CliRunner's stderr-fileno interaction (see TestAddValidate).

        ``HOME``/``cwd`` are redirected to an empty tmp dir so discovery
        finds no candidates and drops into the manual flow — otherwise the
        host's real ``~/.claude.json`` would leak in."""
        import subprocess

        isolated_home = tmp_path / "home"
        isolated_home.mkdir()
        isolated_cwd = tmp_path / "cwd"
        isolated_cwd.mkdir()

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                # The conftest probe stub does not reach a child interpreter,
                # and PATH is inherited: stub it here so init never runs the
                # developer's real ``claude plugin list`` (#1108).
                "import memtomem_stm.cli.proxy as p; "
                "import memtomem_stm.cli.host_bypass as h; "
                "h.codex_extra_servers = lambda _cwd, **kw: []; "
                "p._plugin_bypass_servers = lambda _cwd: []; p.cli()",
                "init",
                "--config",
                str(config),
            ],
            # server name, prefix, transport, command, args, validate=y,
            # mcp-register choice = 3 (skip, prevents shelling out to the
            # host's real `claude` CLI / polluting cwd with .mcp.json)
            input="bad\nbad\nstdio\n__nonexistent_cmd_12345__\n\ny\n3\n",
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(isolated_cwd),
            env={**os.environ, "HOME": str(isolated_home)},
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        combined = proc.stdout + proc.stderr
        assert "probe failed" in combined
        assert "Saving config anyway" in combined
        assert "Saved to:" in proc.stdout

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "bad" in data["upstream_servers"]


# ── init: language preset (--lang) ──────────────────────────────────────


class TestInitLangPreset:
    """``mms init --lang`` selects a token-aware budget preset.

    PR #274 ships KO calibration; EN is the empty-default preset. The
    flag is the scriptable path — non-TTY callers without ``--lang`` get
    "en" silently, which keeps the entire ``TestInit`` suite (and any
    third-party scripted caller) from needing to feed an extra prompt
    line. Existing tests in ``TestInit`` already pin that contract by
    not supplying any lang input and still passing.
    """

    @pytest.fixture(autouse=True)
    def _stub_mcp_integration(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)

    def test_lang_ko_writes_proxy_and_per_server_fields(self, runner, config, no_discovery):
        """KO preset writes proxy-level chars_per_token /
        default_max_result_chars AND per-server max_result_tokens +
        chars_per_token. The manual flow states no ``max_result_chars`` at all
        (#1040), and the token budget would outrank one anyway via PR #274
        precedence.

        The written config is also round-tripped through
        ``ProxyConfig.load_from_file`` so that a preset key the schema does
        not actually accept (a silently-dropped top-level field, e.g. the old
        top-level ``min_response_chars`` that only exists on the nested
        ``ExtractionConfig``) fails here instead of looking applied in the
        raw JSON."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--lang", "ko", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))

        # Proxy-level fields
        assert data["chars_per_token"] == 1.85
        assert data["default_max_result_chars"] == 8500
        # The preset must NOT emit a top-level ``min_response_chars``: it is
        # not a ``ProxyConfig`` field (only ``ExtractionConfig`` has one), so
        # writing it top-level is silently dropped on load — a no-op that
        # advertised a budget it never applied.
        assert "min_response_chars" not in data

        # Per-server fields
        srv = data["upstream_servers"]["filesystem"]
        assert srv["max_result_tokens"] == 2000
        assert srv["chars_per_token"] == 1.85
        # No manual-flow budget: an unstated one inherits the (preset-set)
        # global rather than pinning a literal (#1040).
        assert "max_result_chars" not in srv

        # Round-trip every written proxy-level key through schema validation
        # and assert the *effective* values — this is what catches a
        # silently-dropped (dead) preset key, which a raw-JSON assertion
        # cannot.
        from memtomem_stm.proxy.config import ProxyConfig

        loaded = ProxyConfig.load_from_file(config)
        assert loaded is not None
        assert loaded.chars_per_token == 1.85
        assert loaded.default_max_result_chars == 8500
        # The extraction gate keeps its default — the KO preset never touched
        # it (the removed top-level key would not have reached it anyway).
        assert loaded.extraction.min_response_chars == 500
        loaded_srv = loaded.upstream_servers["filesystem"]
        assert loaded_srv.max_result_tokens == 2000
        assert loaded_srv.chars_per_token == 1.85

    def test_lang_en_writes_no_language_specific_fields(self, runner, config, no_discovery):
        """EN preset is a no-op on the data dict — config matches pre-PR
        behavior exactly. This is the contract that lets existing TestInit
        tests pass without supplying a lang prompt."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--lang", "en", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "chars_per_token" not in data
        assert "min_response_chars" not in data
        assert "default_max_result_chars" not in data

        srv = data["upstream_servers"]["filesystem"]
        assert "max_result_tokens" not in srv
        assert "chars_per_token" not in srv

    def test_no_lang_flag_non_tty_defaults_to_en(self, runner, config, no_discovery):
        """Non-TTY callers (CliRunner is non-TTY) skip the prompt and get EN.

        This pins the contract that the lang prompt does not consume a
        stdin line in scripted contexts — load-bearing for backward
        compat with TestInit."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @modelcontextprotocol/server-fs\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "chars_per_token" not in data
        srv = data["upstream_servers"]["filesystem"]
        assert "max_result_tokens" not in srv

    def test_lang_invalid_choice_rejected(self, runner, config, no_discovery):
        """Click validates --lang against the preset list; bad value aborts
        before any prompt fires (no config side-effect)."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--lang", "xx", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n\n",
        )
        assert result.exit_code != 0
        assert not config.exists()

    def test_lang_ko_with_no_servers_imported_writes_nothing(self, runner, config, monkeypatch):
        """If discovery yields candidates and the user picks none, the wizard
        returns early before save — no config is written even with --lang.
        Pins that --lang doesn't sneak past the empty-pick guard."""
        from memtomem_stm.cli import proxy as proxy_mod

        # Force discovery to surface a candidate (so the import flow runs)
        # but stub _pick_imports to return [] (user toggled nothing).
        monkeypatch.setattr(
            proxy_mod,
            "_discover_candidates",
            lambda _cwd: [_cand("fs", "test", raw={"command": "npx", "args": ["-y", "fs"]})],
        )
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda _c: [])

        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--lang", "ko", *_cfg_args(config)],
        )
        assert result.exit_code == 0
        assert "No servers selected" in result.output
        assert not config.exists()


# ── init: discovery + import helpers ────────────────────────────────────


class TestInitDiscoveryHelpers:
    """Pure-function tests for discovery building blocks. Keep these fast
    and source-free (no file I/O) so the import flow can be reasoned about
    piece by piece."""

    def test_normalize_stdio_entry(self):
        from memtomem_stm.cli.proxy import _normalize_client_entry

        entry = _normalize_client_entry(
            {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem"]}
        )
        assert entry is not None
        assert entry["transport"] == "stdio"
        assert entry["command"] == "npx"
        assert entry["args"] == ["-y", "@modelcontextprotocol/server-filesystem"]
        # Imported entries get our default compression policy and no budget of
        # their own — an unstated one inherits the global (#1040).
        assert entry["compression"] == "auto"
        assert "max_result_chars" not in entry
        # Prefix is intentionally absent — the caller prompts per-server.
        assert "prefix" not in entry

    def test_normalize_http_entry(self):
        from memtomem_stm.cli.proxy import _normalize_client_entry

        entry = _normalize_client_entry({"type": "http", "url": "https://example.com/mcp"})
        assert entry is not None
        assert entry["transport"] == "streamable_http"
        assert entry["url"] == "https://example.com/mcp"

    def test_normalize_sse_entry(self):
        from memtomem_stm.cli.proxy import _normalize_client_entry

        entry = _normalize_client_entry({"type": "sse", "url": "https://example.com/sse"})
        assert entry is not None
        assert entry["transport"] == "sse"

    @pytest.mark.parametrize("absent", ["omitted", None, "", 0, False, [], {}])
    def test_normalize_absent_or_falsy_type_infers_the_transport(self, absent):
        """Omitted, ``null`` and every falsy ``type`` read as no hint, as they
        always have. Falsy non-strings imported before #1267, so a saved
        ``origin.original`` can hold one; eject normalizes it for its drift
        warning, which a ``None`` here would silently drop."""
        from memtomem_stm.cli.proxy import _normalize_client_entry

        def raw(**fields):
            return fields if absent == "omitted" else {"type": absent, **fields}

        stdio = _normalize_client_entry(raw(command="y"))
        assert stdio is not None
        assert (stdio["transport"], stdio["command"]) == ("stdio", "y")
        http = _normalize_client_entry(raw(url="https://e.example"))
        assert http is not None
        assert (http["transport"], http["url"]) == ("streamable_http", "https://e.example")

    @pytest.mark.parametrize("type_hint", [1, True, ["http"], {"k": "v"}])
    def test_normalize_truthy_non_string_type_is_unimportable(self, type_hint):
        """A truthy ``type`` that is not a string used to raise
        ``AttributeError`` (#1267). It names no transport we can read, so the
        entry is unimportable rather than guessed from ``command``/``url``."""
        from memtomem_stm.cli.proxy import _normalize_client_entry

        assert _normalize_client_entry({"type": type_hint, "command": "y"}) is None
        assert _normalize_client_entry({"type": type_hint, "url": "https://e.example"}) is None

    def test_normalize_strips_dangerous_env(self):
        """Same policy as `mms add --env`: never import env keys that could
        hijack a spawned process."""
        from memtomem_stm.cli.proxy import _normalize_client_entry

        entry = _normalize_client_entry(
            {
                "command": "node",
                "args": ["srv.js"],
                "env": {"API_KEY": "ok", "LD_PRELOAD": "/evil.so"},
            }
        )
        assert entry is not None
        assert entry["env"] == {"API_KEY": "ok"}

    @pytest.mark.parametrize("type_hint", ["http", "sse"])
    def test_normalize_copies_headers_for_http_and_sse(self, type_hint):
        """HTTP headers carry auth for remote servers — dropping them at
        import time made header-authenticated servers fail behind STM while
        the direct registration kept working. Unlike env, no dangerous-key
        filter applies (headers never touch a subprocess environment).
        Non-str values are coerced like env values."""
        from memtomem_stm.cli.proxy import _normalize_client_entry

        entry = _normalize_client_entry(
            {
                "type": type_hint,
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer t", "X-Int": 1},
            }
        )
        assert entry is not None
        assert entry["headers"] == {"Authorization": "Bearer t", "X-Int": "1"}

    @pytest.mark.parametrize("headers", [["Authorization: x"], {}, "Authorization=x", None])
    def test_normalize_ignores_non_dict_or_empty_headers(self, headers):
        from memtomem_stm.cli.proxy import _normalize_client_entry

        raw: dict = {"type": "http", "url": "https://example.com/mcp"}
        if headers is not None:
            raw["headers"] = headers
        entry = _normalize_client_entry(raw)
        assert entry is not None
        assert "headers" not in entry

    def test_normalize_rejects_unsupported_shape(self):
        """No command + no url + no recognized type → can't import."""
        from memtomem_stm.cli.proxy import _normalize_client_entry

        assert _normalize_client_entry({}) is None
        assert _normalize_client_entry({"type": "http"}) is None  # url missing
        assert _normalize_client_entry({"command": ""}) is None

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("", []),
            ("none", []),
            ("all", [0, 1, 2]),
            ("ALL", [0, 1, 2]),
            ("1", [0]),
            ("1,3", [0, 2]),
            (" 2 , 1 ", [1, 0]),  # preserves user's ordering
            ("1,1,2", [0, 1]),  # dedupes
        ],
    )
    def test_parse_selection_valid(self, raw, expected):
        from memtomem_stm.cli.proxy import _parse_selection

        assert _parse_selection(raw, 3) == expected

    @pytest.mark.parametrize("raw", ["0", "4", "1,4", "abc", "1-3", "1.5"])
    def test_parse_selection_invalid(self, raw):
        """Out-of-range, ranges, and non-digit tokens reprompt (None)."""
        from memtomem_stm.cli.proxy import _parse_selection

        assert _parse_selection(raw, 3) is None

    def test_suggest_prefix_sanitizes_and_dedupes(self):
        from memtomem_stm.cli.proxy import _suggest_prefix

        assert _suggest_prefix("filesystem", set()) == "filesystem"
        # dashes / dots → underscores
        assert _suggest_prefix("my-server.name", set()) == "my_server_name"
        # leading digit → prefixed so it matches _PREFIX_RE
        assert _suggest_prefix("123", set()) == "s_123"
        # collision → numbered suffix
        assert _suggest_prefix("fs", {"fs"}) == "fs2"
        assert _suggest_prefix("fs", {"fs", "fs2"}) == "fs3"

    @pytest.mark.parametrize(
        "name",
        [
            "filesystem",
            "my-server.name",
            "123",
            "a-–-b",  # odd-length separator run: one `__`-collapse pass isn't enough
            "x  -  y",
            "!!!",
            "한글",
            "_leading_and_trailing_",
        ],
    )
    def test_suggest_prefix_is_always_a_valid_prefix(self, name):
        """Every suggestion must pass the runtime's own format rule. The
        non-interactive import path (#817) saves this value with nobody to
        re-prompt, so an invalid one would strand the user with a config the
        proxy refuses to load."""
        from memtomem_stm.cli.proxy import _suggest_prefix
        from memtomem_stm.proxy import prefixes

        assert prefixes.prefix_format_error(_suggest_prefix(name, set())) is None

    def test_is_self_reference_blocks_recursion(self):
        """STM (mms/memtomem-stm) and the LTM companion (memtomem/
        memtomem-server) must never be imported as upstream servers.

        STM self-proxy → infinite loop on tool calls.
        LTM as upstream → double-registered, since STM already reaches LTM
        via a separate mechanism (CLAUDE.md pipeline invariants)."""
        from memtomem_stm.cli.proxy import _is_self_reference

        # STM itself (command basename).
        assert _is_self_reference({"command": "mms"})
        assert _is_self_reference({"command": "/usr/local/bin/memtomem-stm"})
        assert _is_self_reference({"command": "memtomem-stm-proxy"})
        # LTM companion (command basename).
        assert _is_self_reference({"command": "memtomem-server"})
        assert _is_self_reference({"command": "memtomem"})
        # LTM via uvx wrapper — the blocked name hides in args, not command.
        # This is the shape Claude Code writes: `uvx --from memtomem memtomem-server`.
        assert _is_self_reference(
            {"command": "uvx", "args": ["--from", "memtomem", "memtomem-server"]}
        )
        # Legitimate neighbor names must not be over-matched (substring
        # collisions would flag user-written `memtomem-foo-bar`).
        assert not _is_self_reference({"command": "npx"})
        assert not _is_self_reference({"url": "http://x"})
        assert not _is_self_reference({"command": "uvx", "args": ["--from", "memtomem-notes"]})


class TestIdentityFieldsWidening:
    """Which blocks identity reads, per transport — the rule both operands
    share (#984 codex R2/R4).

    Owned by a test of its own because the candidate side no longer reaches
    every input: `_DiscoveredCandidate` refuses an entry that cannot name a
    transport, so the empty-string row here is exercised through the
    registered operand, which reads its transport out of a hand-editable
    `stm_proxy.json`. Deleting the candidate-side case without this would
    have left the widening branch with no test at all.
    """

    @pytest.mark.parametrize(
        ("transport", "expected"),
        [
            ("stdio", ("env",)),
            ("sse", ("headers",)),
            ("streamable_http", ("headers",)),
            # Unknown means "which field is inert is unknown", not "the other
            # transport": reading it the other way ignored `env` on
            # {"transport": "bogus"} and `headers` on {"transport": ""}.
            ("bogus", ("env", "headers")),
            ("", ("env", "headers")),
            (None, ("env", "headers")),
        ],
    )
    def test_only_an_unknown_transport_widens_to_both_blocks(self, transport, expected):
        from memtomem_stm.cli.proxy import _identity_fields

        assert _identity_fields(transport) == expected

    @pytest.mark.parametrize("transport", ["", "bogus"])
    def test_a_registered_entry_naming_no_known_transport_is_asked_about_both(self, transport):
        """The registered operand's path to the same rule. Both blocks are
        broken here so the answer names both; asking about only one is what
        let a prune delete on an identity nothing established."""
        from memtomem_stm.cli.proxy import _unreadable_identity_fields

        cfg = {"transport": transport, "command": "npx", "env": ["DB=prod"], "headers": ["A: 1"]}
        assert _unreadable_identity_fields(cfg) == ("env", "headers")

    def test_the_registered_reader_refuses_a_broken_block_it_would_otherwise_ignore(self):
        """The caller path, not just the rule. `_stm_identity_entry` is what
        `mms prune` and `--from-clients` ask, and it reads the transport out
        of the config dict `_load` returns verbatim -- no pydantic, no
        normalizer. A `headers` block would be inert on stdio, so a build
        that resolved this entry's empty transport to stdio would call it
        readable and compare it as an identity the config never stated."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {"prefix": "p", "transport": "", "command": "npx", "headers": ["A: 1"]}
        assert _stm_identity_entry(cfg) is None


class TestDiscoveredCandidateRecord:
    """The typed record every discovery consumer reads (#987).

    These pin what the type itself guarantees, so no consumer has to have an
    opinion about a missing field: a candidate carries a verbatim ``raw``, an
    ``entry`` that names its transport, and one derivation of
    ``identity_unreadable``. The fail-closed reasoning three rounds of #984
    spread across four readers lives here now.
    """

    @staticmethod
    def _spec(label: str = "Claude Code (user)"):
        from memtomem_stm.cli.proxy import _SOURCE_BY_LABEL

        return _SOURCE_BY_LABEL[label]

    def _record(self, **overrides):
        from memtomem_stm.cli.proxy import _DiscoveredCandidate

        kwargs = {
            "name": "docs",
            "spec": self._spec(),
            "entry": {"transport": "stdio", "command": "npx"},
            "raw": {"command": "npx"},
            "identity_unreadable": (),
            "source_ref": {"kind": "claude-user"},
        }
        kwargs.update(overrides)
        return _DiscoveredCandidate(**kwargs)

    @pytest.mark.parametrize(
        "entry",
        [
            {},
            {"command": "npx"},
            {"transport": None, "command": "npx"},
            {"transport": "", "command": "npx"},
            {"transport": 3, "command": "npx"},
            None,
        ],
    )
    def test_construction_refuses_an_entry_that_cannot_name_a_transport(self, entry):
        """Which block identity reads follows the transport, so a candidate
        that cannot state one has no answer to give — and the reader that
        defaulted it to stdio read an HTTP entry's broken `headers` as inert,
        on the one path that deletes on a bare name match (#984 codex R3).

        `""` is refused here rather than widened: an empty string names no
        transport, so it belongs with the absent case. The widening it used
        to take is still `_identity_fields`' answer for the registered
        operand — pinned in `TestIdentityFieldsWidening`."""
        with pytest.raises(ValueError, match="transport"):
            self._record(entry=entry)

    @pytest.mark.parametrize("raw", [None, ["command=npx"], "npx"])
    def test_construction_refuses_a_candidate_with_no_verbatim_entry(self, raw):
        """`raw` is what eject restores and what identity is asked about; a
        candidate without one used to make both silently degrade."""
        with pytest.raises(ValueError, match="raw"):
            self._record(raw=raw)

    def test_an_unrecognized_transport_is_still_constructible(self):
        """Deliberately not validated against a list: `_identity_fields`
        answers an unknown string by widening to both blocks, and a second
        transport table here would be the drift this record ends."""
        rec = self._record(entry={"transport": "bogus", "command": "npx"})
        assert rec.transport == "bogus"

    @pytest.mark.parametrize(
        ("transport", "raw", "expected"),
        [
            ("stdio", {"command": "npx", "env": {"TOKEN": "t"}}, ()),
            # A stray `headers` on a stdio entry is inert — no signature
            # carries it, so refusing on it would contradict `_same_server`.
            ("stdio", {"command": "npx", "headers": ["X: 1"]}, ()),
            ("stdio", {"command": "npx", "env": ["DB=prod"]}, ("env",)),
            ("sse", {"url": "https://x/sse", "headers": ["A: 1"]}, ("headers",)),
            ("sse", {"url": "https://x/sse", "env": ["DB=prod"]}, ()),
            ("streamable_http", {"url": "https://x", "headers": "A: 1"}, ("headers",)),
            # Unknown transport → both blocks are asked, because which one is
            # inert is exactly what is unknown (#984 codex R4).
            ("bogus", {"command": "npx", "env": ["DB=prod"]}, ("env",)),
            ("http2", {"command": "npx", "headers": ["A: 1"]}, ("headers",)),
            (
                "bogus",
                {"command": "npx", "env": ["DB=prod"], "headers": ["A: 1"]},
                ("env", "headers"),
            ),
        ],
    )
    def test_from_scan_derives_identity_from_raw_with_the_entrys_transport(
        self, transport, raw, expected
    ):
        """One derivation, from the verbatim entry, keyed on the *normalized*
        transport — the host config states a `type` hint the normalizer
        resolves, and normalization erases a broken block before identity
        could see it (#984)."""
        from memtomem_stm.cli.proxy import _DiscoveredCandidate

        rec = _DiscoveredCandidate.from_scan(
            "docs",
            self._spec(),
            raw=raw,
            entry={"transport": transport, **raw},
            source_ref={"kind": "claude-user"},
        )
        assert rec.identity_unreadable == expected

    def test_from_scan_copies_the_verbatim_entry(self):
        """The scan hands in the object it read out of the host file."""
        from memtomem_stm.cli.proxy import _DiscoveredCandidate

        raw = {"command": "npx", "env": {"TOKEN": "t"}}
        rec = _DiscoveredCandidate.from_scan(
            "docs",
            self._spec(),
            raw=raw,
            entry={"transport": "stdio", "command": "npx"},
            source_ref={"kind": "claude-user"},
        )
        raw["env"]["TOKEN"] = "mutated"
        raw["added"] = True
        assert rec.raw == {"command": "npx", "env": {"TOKEN": "t"}}

    def test_duplicate_in_is_the_labels_of_the_duplicates_in_order(self):
        dup_a = self._record(spec=self._spec("Claude Desktop"))
        dup_b = self._record(spec=self._spec("Cursor (user)"))
        rec = self._record(duplicates=(dup_a, dup_b))
        assert rec.duplicate_in == ("Claude Desktop", "Cursor (user)")

    def test_registrations_is_the_winner_then_its_duplicates(self):
        """The sequence every prune surface acts on."""
        dup = self._record(spec=self._spec("Claude Desktop"))
        rec = self._record(duplicates=(dup,))
        assert [r.source for r in rec.registrations] == [
            "Claude Code (user)",
            "Claude Desktop",
        ]
        assert rec.registrations[0] is rec

    def test_a_candidate_with_no_duplicates_registers_only_itself(self):
        rec = self._record()
        assert rec.duplicate_in == ()
        assert rec.registrations == (rec,)

    def test_source_and_repo_local_come_from_the_spec(self):
        """One table answers both, so a label with no spec — the third state
        four readers each handled differently — cannot be built."""
        from memtomem_stm.cli.proxy import _SOURCE_SPECS

        for spec in _SOURCE_SPECS:
            rec = self._record(spec=spec)
            assert rec.source == spec.label
            assert rec.is_repo_local is spec.is_repo_local

    def test_the_record_is_frozen_and_accumulates_by_replacement(self):
        import dataclasses

        rec = self._record(identity_unreadable=("env",))
        with pytest.raises(dataclasses.FrozenInstanceError):
            rec.name = "other"
        grown = dataclasses.replace(rec, duplicates=(self._record(),))
        assert grown.identity_unreadable == ("env",)
        assert rec.duplicates == ()

    def test_a_conflict_record_carries_no_verbatim_entry(self):
        """A conflict names a server the operator is not acting on, whose
        command line and env can carry their credentials: name the field,
        never echo the value (#981 codex R1). Typed as the absence of the
        field so a reporting helper cannot reach for one."""
        import dataclasses

        from memtomem_stm.cli.proxy import _ConflictRecord

        # ``locator`` is where the entry is stored (file, then JSON slot), so a
        # registration read from the same place can be told apart (#1922). It
        # holds nothing of the entry itself.
        assert {f.name for f in dataclasses.fields(_ConflictRecord)} == {
            "source",
            "source_ref",
            "locator",
        }


class TestInitDiscoverySources:
    """`_discover_candidates` reads five source files (project `.mcp.json`,
    `~/.claude.json`, Claude Desktop config, and Cursor's user and project
    `mcp.json`) and dedupes by name in that priority order. Each test sets up
    a sandbox HOME + cwd to simulate a user with specific configs already
    present."""

    def _setup_home(self, tmp_path: Path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        set_home(monkeypatch, home)
        # Redirect the macOS-specific Desktop path into our sandbox too.
        desktop = home / "Library/Application Support/Claude"
        desktop.mkdir(parents=True)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod,
            "_desktop_config_path",
            lambda: desktop / "claude_desktop_config.json",
        )
        return home, cwd, desktop

    def test_skips_an_invalid_utf8_name_but_keeps_its_siblings(self, tmp_path, monkeypatch, capsys):
        """A host config can carry a name the STM config must never store
        (``"\\udcff"`` is a legal JSON escape), but dropping it must not cost
        the servers listed beside it — and must not be silent, or "No MCP
        servers found" becomes the only clue when it is the sole entry (#757).
        """
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "bad\udcffname": {"command": "npx", "args": ["-y", "@bad"]},
                        "filesystem": {"command": "npx", "args": ["-y", "@fs"]},
                    }
                }
            ),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)

        assert {c.name for c in cands} == {"filesystem"}
        err = capsys.readouterr().err
        assert "not valid UTF-8" in err
        # The diagnostic names the entry without echoing the raw code unit —
        # doing that is the crash it exists to avoid.
        assert "\\udcff" in err

    def test_skips_a_non_string_type_but_keeps_its_siblings(self, tmp_path, monkeypatch, capsys):
        """A truthy ``type`` that is not a string used to raise ``AttributeError``
        out of the whole scan, so one hand-edited entry hid every other
        server in every host config (#1267). It is unimportable, not fatal.
        """
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "bad": {"type": 1, "command": "x"},
                        "ok": {"command": "y"},
                    }
                }
            ),
            encoding="utf-8",
        )
        # A later source, so a scan that stopped at the bad file would miss it.
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"later": {"command": "z"}}}), encoding="utf-8"
        )

        cands = _discover_candidates(cwd)

        assert {c.name: c.entry["command"] for c in cands} == {"ok": "y", "later": "z"}
        # Not silent: ``--select bad`` would otherwise say no client has it.
        err = capsys.readouterr().err
        assert "skipping 'bad' from .mcp.json (project)" in err
        assert "'type' is not a string" in err

    def test_discovers_claude_code_user_scope(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "filesystem": {"command": "npx", "args": ["-y", "@fs"]},
                        "docs": {"type": "http", "url": "https://docs.example/mcp"},
                    }
                }
            ),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        names = {c.name for c in cands}
        assert names == {"filesystem", "docs"}
        fs = next(c for c in cands if c.name == "filesystem")
        assert fs.source == "Claude Code (user)"
        assert fs.entry["transport"] == "stdio"
        # Origin capture (#475): verbatim raw + structured source ref.
        assert fs.raw == {"command": "npx", "args": ["-y", "@fs"]}
        assert fs.source_ref == {"kind": "claude-user"}

    def test_discovers_claude_code_project_scope_with_path(self, tmp_path, monkeypatch):
        """Per-project entries in ``~/.claude.json`` carry the resolved cwd in
        ``source_ref.path`` — ``mms eject`` restores via ``claude mcp add-json
        -s local``, which resolves the project by cwd (#475)."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".git").mkdir()  # cwd keys its own project entry (#1271)
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "projects": {
                        claude_key(cwd): {
                            "mcpServers": {"proj-tool": {"command": "node", "args": ["a.js"]}}
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].source == "Claude Code (project)"
        assert cands[0].source_ref == {
            "kind": "claude-project",
            "path": str(cwd.resolve()),
        }
        assert cands[0].raw == {"command": "node", "args": ["a.js"]}

    def test_raw_is_verbatim_where_normalization_is_lossy(self, tmp_path, monkeypatch):
        """``_normalize_client_entry`` drops dangerous env keys and unknown
        fields (HTTP ``headers`` are copied since the headers-plumbing
        change). ``raw`` must keep everything verbatim — it is the restore
        payload for ``mms eject`` (#475)."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        raw_entry = {
            "type": "http",
            "url": "https://api.example/mcp",
            "headers": {"Authorization": "Bearer tok"},
            "unknown_host_field": True,
        }
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"api": raw_entry}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].raw == raw_entry
        assert cands[0].entry["headers"] == {"Authorization": "Bearer tok"}
        assert "unknown_host_field" not in cands[0].entry

    def test_discovers_desktop_config(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _discover_candidates

        _, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps({"mcpServers": {"fetch": {"command": "uvx", "args": ["mcp-server-fetch"]}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].name == "fetch"
        assert cands[0].source == "Claude Desktop"

    def test_discovers_project_mcp_json_in_cwd(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _discover_candidates

        _, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"dev-tool": {"command": "node", "args": ["x.js"]}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].source == ".mcp.json (project)"
        assert cands[0].source_ref == {
            "kind": "mcp-json",
            "path": str((cwd / ".mcp.json").resolve()),
        }

    def test_discovers_cursor_user_config(self, tmp_path, monkeypatch):
        """The gate message names ``.cursor/mcp.json``; this path never read it.

        ``mms import`` scans both Cursor files and marks the project one
        repo-local, so the shared message was accurate there and overstated
        here — a user who read it concluded their Cursor entries had been
        considered (#955).
        """
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".cursor").mkdir()
        (home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"cursor-tool": {"command": "node", "args": ["c.js"]}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].source == "Cursor (user)"
        assert cands[0].source_ref == {"kind": "cursor-user"}
        assert cands[0].is_repo_local is False
        assert cands[0].entry["command"] == "node"
        assert "cwd" not in cands[0].entry

    def test_discovers_cursor_project_config_as_repo_local(self, tmp_path, monkeypatch):
        """The checkout's own ``.cursor/mcp.json`` carries the repo-local marker.

        Same rule as ``.mcp.json``: the marker keys on where the file lives,
        not on which client wrote it, because that is what makes the command
        inside it untrusted.
        """
        from memtomem_stm.cli.proxy import _discover_candidates

        _, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".cursor").mkdir()
        (cwd / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].source == "Cursor (project)"
        assert cands[0].is_repo_local is True
        assert cands[0].source_ref == {
            "kind": "cursor-project",
            "path": str((cwd / ".cursor" / "mcp.json").resolve()),
        }
        assert cands[0].entry["cwd"] == str(cwd.resolve())

    def test_cursor_labels_match_the_import_scanner(self, tmp_path, monkeypatch):
        """Two discovery tables, one set of names.

        ``mms import`` and ``mms add --from-clients`` read the same files
        through different code. A label that drifts between them makes the
        same entry look like two different registrations to anyone reading
        both commands' output.
        """
        from memtomem_stm.cli.proxy import _SOURCE_BY_LABEL
        from memtomem_stm.mms import import_hosts

        _, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".cursor").mkdir()
        (cwd / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"t": {"command": "node"}}}),
            encoding="utf-8",
        )

        scanned = import_hosts.scan_cursor(cwd)
        assert scanned, "positive control: the scanner must find the file too"
        for cand in scanned:
            assert cand.source_label in _SOURCE_BY_LABEL
            spec = _SOURCE_BY_LABEL[cand.source_label]
            assert spec.is_repo_local == cand.is_repo_local

    def test_cursor_loses_the_dedupe_to_a_claude_source(self, tmp_path, monkeypatch):
        """Appended last, so no existing entry changes the label it reports."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "shared-side"}}}),
            encoding="utf-8",
        )
        (home / ".cursor").mkdir()
        (home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "shared-side"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].source == "Claude Code (user)"
        assert cands[0].entry["command"] == "shared-side"
        assert cands[0].duplicate_in == ("Cursor (user)",)

    def test_a_wrong_typed_cursor_mcp_servers_is_silent(self, tmp_path, monkeypatch):
        """A truthy non-dict ``mcpServers`` must not crash the whole scan."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".cursor").mkdir()
        (home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": ["not", "a", "dict"]}), encoding="utf-8"
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"survivor": {"command": "node"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert {c.name for c in cands} == {"survivor"}

    def test_dedupes_by_name_priority(self, tmp_path, monkeypatch):
        """Same name AND same identity in multiple sources → first-priority
        wins, others recorded in ``duplicate_in`` so the UI can show the
        overlap."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "a"}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "a"}}}),
            encoding="utf-8",
        )
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "a"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].entry["command"] == "a"  # .mcp.json wins
        assert cands[0].duplicate_in == ("Claude Code (user)", "Claude Desktop")
        assert cands[0].conflicts == ()
        # Structured duplicate records (#475): every losing source keeps its
        # kind + verbatim raw so origin.duplicates and the prune backup log
        # (PR2) can address each source individually.
        assert [(d.source, d.source_ref, d.raw) for d in cands[0].duplicates] == [
            ("Claude Code (user)", {"kind": "claude-user"}, {"command": "a"}),
            ("Claude Desktop", {"kind": "claude-desktop"}, {"command": "a"}),
        ]

    def test_a_divergent_same_name_entry_is_a_conflict_not_a_duplicate(self, tmp_path, monkeypatch):
        """Three servers that merely share a name are not one server
        registered three times. Every prune surface acts on ``[source,
        *duplicate_in]``, so recording the losers there deleted two unrelated
        registrations (#981). They land in ``conflicts`` instead, which no prune
        execution, backup or provenance consumer reads."""
        from dataclasses import fields

        from memtomem_stm.cli.proxy import _ConflictRecord, _discover_candidates

        home, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "a"}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "b"}}}),
            encoding="utf-8",
        )
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "c", "env": {"TOKEN": "s3cret"}}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].entry["command"] == "a"  # .mcp.json still wins
        assert cands[0].duplicate_in == ()
        assert cands[0].duplicates == ()
        assert [c.source for c in cands[0].conflicts] == [
            "Claude Code (user)",
            "Claude Desktop",
        ]
        assert [c.source_ref for c in cands[0].conflicts] == [
            {"kind": "claude-user"},
            {"kind": "claude-desktop"},
        ]
        # Label, structured source and locator only. Neither the verbatim ``raw`` nor
        # the normalized ``entry`` is kept: nothing backs up or ejects a
        # conflict, and both carry the other server's command line and env.
        # The type is asserted before its fields are: a `_DiscoveredCandidate`
        # answers `.source` and `.source_ref` too, so a scan that appended one
        # here would satisfy every assertion above while carrying the other
        # server's `raw` and `entry` (#988 review 2).
        assert [type(c) for c in cands[0].conflicts] == [_ConflictRecord, _ConflictRecord]
        assert {f.name for f in fields(_ConflictRecord)} == {"source", "source_ref", "locator"}
        # Where each is stored, and no more: the file, then the JSON slot.
        assert [c.locator[1:] for c in cands[0].conflicts] == [("mcpServers",), ("mcpServers",)]
        assert all(Path(c.locator[0]).is_absolute() for c in cands[0].conflicts)

    def test_a_same_name_entry_differing_only_in_env_is_a_conflict(self, tmp_path, monkeypatch):
        """Same command line, different database: two servers (#983). The
        loser used to ride in on the name and be pruned with the winner."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"db": {"command": "npx", "env": {"DB": "prod"}}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"db": {"command": "npx", "env": {"DB": "staging"}}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ()
        assert [c.source for c in cands[0].conflicts] == ["Claude Code (user)"]

    def test_a_same_name_http_entry_with_other_headers_is_a_conflict(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "api": {
                            "type": "http",
                            "url": "https://x/mcp",
                            "headers": {"Authorization": "Bearer a"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "api": {
                            "type": "http",
                            "url": "https://x/mcp",
                            "headers": {"Authorization": "Bearer b"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ()
        assert [c.source for c in cands[0].conflicts] == ["Claude Code (user)"]

    def test_a_difference_identity_normalizes_away_is_still_a_duplicate(
        self, tmp_path, monkeypatch
    ):
        """The two differences identity normalizes away must not split a
        pair, or a prune could never collapse the dual path an import
        created. They are normalized for different reasons: a dangerous env
        key because import strips it *before* identity ever sees it, so this
        half pins the end-to-end outcome rather than the comparator's own
        filter (``TestServerIdentity`` pins that); a header name's case
        because HTTP says the name is case-insensitive, and here it is
        identity that folds it — the normalizer preserves the spelling, so
        this half does exercise the comparator.

        Green against the pre-#983 code, which compared neither field;
        verified red against the rejected variant that compares header names
        case-sensitively."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "db": {"command": "npx", "env": {"DB": "prod", "NODE_OPTIONS": "a"}}
                    }
                }
            ),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"db": {"command": "npx", "env": {"DB": "prod"}}}}),
            encoding="utf-8",
        )
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "api": {
                            "type": "http",
                            "url": "https://x/mcp",
                            "headers": {"AUTHORIZATION": "Bearer a"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (home / ".cursor").mkdir()
        (home / ".cursor" / "mcp.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "api": {
                            "type": "http",
                            "url": "https://x/mcp",
                            "headers": {"authorization": "Bearer a"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        by_name = {c.name: c for c in _discover_candidates(cwd)}
        assert by_name["db"].duplicate_in == ("Claude Code (user)",)
        assert by_name["db"].conflicts == ()
        assert by_name["api"].duplicate_in == ("Cursor (user)",)
        assert by_name["api"].conflicts == ()

    def test_a_same_name_entry_differing_only_in_args_is_a_conflict(self, tmp_path, monkeypatch):
        """Args are their own part of identity — a shared command is not a
        shared server."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"fs": {"command": "npx", "args": ["-y", "@fs", "/a"]}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"fs": {"command": "npx", "args": ["-y", "@fs", "/b"]}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ()
        assert [c.source for c in cands[0].conflicts] == ["Claude Code (user)"]

    def test_a_same_name_http_entry_on_another_url_is_a_conflict(self, tmp_path, monkeypatch):
        """An HTTP entry is its URL, so two URLs are two servers."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"api": {"type": "http", "url": "https://a.example/mcp"}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"api": {"type": "http", "url": "https://b.example/mcp"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ()
        assert [c.source for c in cands[0].conflicts] == ["Claude Code (user)"]

    def test_one_source_can_duplicate_while_another_conflicts(self, tmp_path, monkeypatch):
        """The two states are per source, not per name: a name can be both
        genuinely dual-registered and shadowed by an unrelated server."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "same"}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "same"}}}),
            encoding="utf-8",
        )
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps({"mcpServers": {"shared": {"command": "other"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ("Claude Code (user)",)
        assert [c.source for c in cands[0].conflicts] == ["Claude Desktop"]

    def test_a_checkout_less_source_still_duplicates_a_checkout_scoped_winner(
        self, tmp_path, monkeypatch
    ):
        """Positive control for the identity comparison: the winner's cwd is
        implied by its checkout-scoped source and the loser states none, which
        :func:`_same_server` reads as a match. Without this the new split
        would call every ``.mcp.json`` + user-scope pair a conflict and quietly
        stop pruning the dual path it exists to collapse."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ("Claude Code (user)",)
        assert cands[0].conflicts == ()

    def test_an_explicit_cursor_cwd_matches_the_winners_implied_one(self, tmp_path, monkeypatch):
        """The other half of the control: a Cursor-project entry carries an
        explicit ``cwd`` while the ``.mcp.json`` winner only implies one. Both
        name this checkout, so they are one server.

        This outcome does not by itself prove the identity pair is used --
        ``_same_server`` reads a missing ``cwd`` as a wildcard, so comparing
        the normalized entries would also call these two a duplicate. What
        the operands actually are is pinned by
        ``test_the_comparison_receives_the_identity_pair`` (codex R1)."""
        from memtomem_stm.cli.proxy import _discover_candidates

        _home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        (cwd / ".cursor").mkdir()
        (cwd / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert len(cands) == 1
        assert cands[0].duplicate_in == ("Cursor (project)",)
        assert cands[0].conflicts == ()

    def test_the_comparison_receives_the_identity_pair(self, tmp_path, monkeypatch):
        """Both operands must go through ``_candidate_identity_entry``.

        Every outcome test here passes against the raw normalized entries too:
        within one scan each checkout-scoped source resolves to the scanned
        directory, and ``_same_server`` reads a missing ``cwd`` as a wildcard,
        so the implied cwd can only agree with what the raw comparison already
        concluded. That makes the pair unfalsifiable by outcome, and dropping
        the wrapper would go unnoticed until discovery reads a source that
        implies some *other* checkout. Pin the operands instead (codex R1).
        """
        from memtomem_stm.cli import proxy as proxy_mod

        _home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (cwd / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        (cwd / ".cursor").mkdir()
        (cwd / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )

        seen_pairs: list[tuple] = []
        real = proxy_mod._same_server

        def spy(a, b):
            seen_pairs.append((a.get("cwd"), b.get("cwd")))
            return real(a, b)

        monkeypatch.setattr(proxy_mod, "_same_server", spy)
        proxy_mod._discover_candidates(cwd)

        checkout = str(cwd.resolve())
        # The winner's cwd is implied by its checkout-scoped source and is
        # absent from its normalized entry, so a raw comparison would pass
        # None on the left. Membership rather than an exact list: what is
        # pinned is the operands, and a refactor that adds a comparison
        # elsewhere in the scan is not this test's business (codex R2).
        assert seen_pairs, "the classification never called _same_server"
        assert (checkout, checkout) in seen_pairs

    def test_skips_self_reference(self, tmp_path, monkeypatch):
        """Imports of STM (``mms``) or LTM (``memtomem-server``, either as
        direct command or under ``uvx --from memtomem``) are filtered so
        users never accidentally configure STM to proxy itself or to
        double-register the LTM companion."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "mms-self": {"command": "mms"},
                        "memtomem": {
                            "command": "uvx",
                            "args": ["--from", "memtomem", "memtomem-server"],
                        },
                        "real": {"command": "npx", "args": ["x"]},
                    }
                }
            ),
            encoding="utf-8",
        )

        cands = _discover_candidates(cwd)
        assert [c.name for c in cands] == ["real"]

    def test_missing_and_malformed_sources_are_silent(self, tmp_path, monkeypatch):
        """Discovery is best-effort: a malformed JSON file shouldn't crash
        ``mms init`` — it just yields nothing from that source."""
        from memtomem_stm.cli.proxy import _discover_candidates

        home, cwd, _ = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text("{ not json", encoding="utf-8")

        assert _discover_candidates(cwd) == []


class TestInitImportFlow:
    """End-to-end ``mms init`` when discovery finds candidates. We stub
    ``_discover_candidates`` directly to focus on the select + prefix UI;
    source parsing is covered in ``TestInitDiscoverySources``.

    Same ``_run_mcp_integration`` stub as ``TestInit`` — the MCP-client
    registration step is tested independently in ``TestInitMcpRegistration``.
    ``_handle_source_prune`` is stubbed for the same reason: this class is
    about the select + prefix UI, and prune coverage lives in
    ``TestInitPruneOriginals`` / ``TestPruneCommand``."""

    @pytest.fixture(autouse=True)
    def _stub_post_save(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)
        monkeypatch.setattr(proxy_mod, "_handle_source_prune", lambda *_a, **_kw: ([], [], []))

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def test_import_all_imports_every_candidate(self, runner, config, monkeypatch):
        """Default answer 'all' + accept suggested prefixes → every
        discovered server is imported with transport/command preserved."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@fs"],
                        "compression": "auto",
                        "max_result_chars": 8000,
                    },
                ),
                _cand(
                    "docs",
                    "Claude Desktop",
                    entry={
                        "transport": "streamable_http",
                        "url": "https://docs.example/mcp",
                        "compression": "auto",
                        "max_result_chars": 8000,
                    },
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n\n",  # pick all, accept default prefix for each
        )
        assert result.exit_code == 0, result.output
        assert "Found 2 MCP server" in result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        servers = data["upstream_servers"]
        assert set(servers) == {"filesystem", "docs"}
        assert servers["filesystem"]["command"] == "npx"
        assert servers["filesystem"]["prefix"] == "filesystem"  # default suggestion
        assert servers["docs"]["url"] == "https://docs.example/mcp"

    def test_init_filters_every_repo_local_source_not_one_label(self, runner, config, monkeypatch):
        """``init``'s filter compared a label; the marker is what carries the rule.

        Discovery grew a second repo-local source (#955), and a label-equality
        filter walks straight past it — adopting a command the checkout
        supplied without the acknowledgement the flag exists to collect.
        """
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "user-tool",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
                _cand(
                    "cursor-repo-tool",
                    "Cursor (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )

        assert result.exit_code == 0, result.output
        assert "Found 1 MCP server" in result.output
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"user-tool"}

    def test_init_still_filters_a_marker_less_project_candidate(self, runner, config, monkeypatch):
        """Switching to the marker must not ADMIT what the label refused (#955).

        Discovery always sets the marker, so this shape comes from elsewhere —
        but the old filter compared the label, and a marker-only replacement
        would let a candidate carrying that label and no marker straight
        through. The label is still the fallback.
        """
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "user-tool",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
                _cand(
                    "legacy-project-tool",
                    ".mcp.json (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )

        assert result.exit_code == 0, result.output
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"user-tool"}

    def test_init_adopts_a_repo_local_source_with_the_flag(self, runner, config, monkeypatch):
        """Positive control: the filter is the flag's, not a blanket refusal."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "cursor-repo-tool",
                    "Cursor (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--allow-project-configs", *_cfg_args(config)],
            input="all\n\n",
        )

        assert result.exit_code == 0, result.output
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"cursor-repo-tool"}

    def test_user_typed_duplicate_prefix_reprompts(self, runner, config, monkeypatch):
        """Overriding the suggested prefix with one already claimed in the
        same run re-prompts instead of saving a config the runtime pydantic
        validator would refuse to load."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "X", entry={"transport": "stdio", "command": "ca"}),
                _cand("b", "Y", entry={"transport": "stdio", "command": "cb"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            # pick all; accept default 'a'; type colliding 'a' for the
            # second server (re-prompt), then a unique 'b2'.
            input="all\n\na\nb2\n",
        )
        assert result.exit_code == 0, result.output
        assert "already used" in result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["a"]["prefix"] == "a"
        assert data["upstream_servers"]["b"]["prefix"] == "b2"

    def test_import_subset_by_number(self, runner, config, monkeypatch):
        """Numeric picks only import the chosen servers — not all of them."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "X", entry={"transport": "stdio", "command": "ca"}),
                _cand("b", "Y", entry={"transport": "stdio", "command": "cb"}),
                _cand("c", "Z", entry={"transport": "stdio", "command": "cc"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="1,3\n\n\n",  # pick a + c, default prefixes
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert set(data["upstream_servers"]) == {"a", "c"}

    def test_empty_selection_exits_without_saving(self, runner, config, monkeypatch):
        """When candidates are present but the user picks none (``none`` in
        fallback / Cancel in TUI / Confirm-with-nothing-toggled), we exit
        cleanly without writing a config. The previous behavior of
        auto-dropping into a 'Adding a server manually:' prompt was
        confusing — users who didn't pick anything almost never intended to
        type a new server inline. They either wanted to re-think (rerun
        init) or run ``mms add`` explicitly."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("filesystem", "Claude Code", entry={"transport": "stdio", "command": "npx"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="none\n",
        )
        assert result.exit_code == 0, result.output
        assert "No servers selected" in result.output
        # The guidance points users at the two legitimate next steps.
        assert "rerun `mms init`" in result.output
        assert "mms add" in result.output
        # Nothing saved — a subsequent `init` should not see a pre-existing config.
        assert not config.exists()

    def test_invalid_selection_reprompts(self, runner, config, monkeypatch):
        """Out-of-range indices don't save garbage; they reprompt."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("one", "X", entry={"transport": "stdio", "command": "x"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="5\n1\n\n",  # bad → retry with "1" → accept default prefix
        )
        assert result.exit_code == 0, result.output
        assert "Invalid:" in result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "one" in data["upstream_servers"]

    def test_tty_select_loop_toggles_and_confirms(self, runner, config, monkeypatch):
        """TUI path uses ``questionary.select`` in a loop: Enter on an
        item toggles it, Enter on the Confirm sentinel commits. CliRunner
        can't fake a TTY, so we force ``_should_use_tui`` True and stub
        ``questionary.select`` to script a fixed sequence of user actions."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        # Sequence the fake user will perform: toggle 0, toggle 2, Confirm.
        # Each questionary.select() call returns the next scripted action.
        actions = iter([0, 2, proxy_mod._TUI_CONFIRM])
        observed_choice_counts: list[int] = []

        class _Scripted:
            def __init__(self, result):
                self._result = result

            def ask(self):
                return self._result

        def fake_select(message, choices, **kwargs):
            # Accept arbitrary kwargs (style, default, use_arrow_keys,
            # use_jk_keys, use_emacs_keys) so this stub survives future
            # param additions without brittle signature drift.
            observed_choice_counts.append(len(choices))
            return _Scripted(next(actions))

        import questionary

        monkeypatch.setattr(questionary, "select", fake_select)

        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "X", entry={"transport": "stdio", "command": "ca"}),
                _cand("b", "Y", entry={"transport": "stdio", "command": "cb"}),
                _cand("c", "Z", entry={"transport": "stdio", "command": "cc"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="\n\n",  # default prefix for each of the 2 picked servers
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert set(data["upstream_servers"]) == {"a", "c"}  # index 1 ("b") not toggled
        # 3 iterations of the select loop: 2 toggles + 1 Confirm.
        assert len(observed_choice_counts) == 3
        # Each render shows: 3 candidates + Separator + Confirm + Cancel = 6 items.
        assert all(n == 6 for n in observed_choice_counts)

    def test_tui_cancel_exits_without_saving(self, runner, config, monkeypatch):
        """Cancel sentinel (or Ctrl-C → None from questionary) exits the
        wizard cleanly without writing a config. Contrast with the older
        behavior that silently dropped into a manual name prompt — users
        found that confusing when they just wanted to bail out."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        class _Scripted:
            def ask(self):
                return proxy_mod._TUI_CANCEL

        import questionary

        monkeypatch.setattr(questionary, "select", lambda *a, **kw: _Scripted())

        self._stub_candidates(
            monkeypatch,
            [
                _cand("x", "src", entry={"transport": "stdio", "command": "xx"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="",  # no prompts should fire after Cancel
        )
        assert result.exit_code == 0, result.output
        assert "No servers selected" in result.output
        assert not config.exists()

    def test_tui_confirm_with_nothing_toggled_exits_without_saving(
        self, runner, config, monkeypatch
    ):
        """Confirm with an empty selection is semantically 'I'm done and
        I picked nothing' — same outcome as Cancel, since there's nothing
        to save."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        class _Scripted:
            def ask(self):
                return proxy_mod._TUI_CONFIRM

        import questionary

        monkeypatch.setattr(questionary, "select", lambda *a, **kw: _Scripted())

        self._stub_candidates(
            monkeypatch,
            [
                _cand("x", "src", entry={"transport": "stdio", "command": "xx"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output
        assert "No servers selected" in result.output
        assert not config.exists()

    def test_non_default_config_surfaces_management_hint(self, runner, config, monkeypatch):
        """When `--config` deviates from ``~/.memtomem/stm_proxy.json``
        the tail of the output must print ``mms list --config <path>``
        / ``mms health --config <path>`` so the user doesn't get tripped
        up by ``mms list`` silently reading the empty default config.
        Caught during dogfooding with a throwaway ``/tmp/*.json`` test
        path — the gap was confusing."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("only", "X", entry={"transport": "stdio", "command": "c"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "Manage this config:" in result.output
        # Hints must name the actual resolved path so the user can copy
        # them verbatim — no ``{path}`` placeholder leakage.
        assert f"mms list --config {config.resolve()}" in result.output
        assert f"mms health --config {config.resolve()}" in result.output

    def test_management_hint_is_shell_safe_for_whitespace_paths(
        self, runner, tmp_path, monkeypatch
    ):
        """The `Manage this config` block prints three `mms … --config
        <path>` commands. With a whitespace-bearing config path each must
        round-trip through `shlex.split` to the exact argv rather than
        splitting the path into wrong arguments (#743)."""
        cfg_dir = tmp_path / "dir with space"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        self._stub_candidates(
            monkeypatch,
            [
                _cand("only", "X", entry={"transport": "stdio", "command": "c"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        resolved = str(config.resolve())
        expected = {
            "mms list": ["mms", "list", "--config", resolved],
            "mms health": ["mms", "health", "--config", resolved],
            "mms add": ["mms", "add", "--import", "--config", resolved],
        }
        for marker, argv in expected.items():
            line = next(ln for ln in result.output.splitlines() if marker in ln)
            assert shlex.split(line.strip()) == argv

    def test_default_config_does_not_show_management_hint(self, runner, tmp_path, monkeypatch):
        """Inverse of the above: when the user accepts the default
        config path, the hint is noise and should not print. We stub
        ``_DEFAULT_CONFIG`` to a tmp path so this test can match the
        "default" case without actually writing to the user's real
        ``~/.memtomem/stm_proxy.json``."""
        from memtomem_stm.cli import proxy as proxy_mod

        fake_default = tmp_path / "default_stm_proxy.json"
        monkeypatch.setattr(proxy_mod, "_DEFAULT_CONFIG", fake_default)

        self._stub_candidates(
            monkeypatch,
            [
                _cand("only", "X", entry={"transport": "stdio", "command": "c"}),
            ],
        )
        # Invoke without --config so the command picks up the (patched) default.
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--config", str(fake_default)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "Manage this config:" not in result.output

    def test_import_prompts_prefix_per_pick(self, runner, config, monkeypatch):
        """User-entered prefix overrides the suggested default, and each
        selected server gets its own prompt."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand("filesystem", "X", entry={"transport": "stdio", "command": "npx"}),
                _cand("github", "Y", entry={"transport": "stdio", "command": "npx"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\nfs\ngh\n\n",  # custom prefixes for both
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["upstream_servers"]["filesystem"]["prefix"] == "fs"
        assert data["upstream_servers"]["github"]["prefix"] == "gh"


# ── MCP client registration (3-way prompt) ──────────────────────────────


class TestRunClaudeMcp:
    """The single shell-out seam ``_run_claude_mcp`` goes through
    ``_run_cli_tree``, which pins ``encoding="utf-8"`` (memtomem-stm#302 P0)
    and kills the process group on timeout (#1704) — both pinned in
    ``test_host_cli_tree_kill.py``."""

    def test_forwards_to_the_tree_runner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import subprocess

        from memtomem_stm.cli import proxy as proxy_mod

        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_tree(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(proxy_mod, "_run_cli_tree", fake_tree)
        proxy_mod._run_claude_mcp(["claude", "mcp", "list"], cwd="/somewhere")

        assert calls == [
            (["claude", "mcp", "list"], {"timeout": 5, "cwd": "/somewhere", "stdin": None})
        ]


class _FakeClaudeResult:
    """Lightweight stand-in for ``subprocess.CompletedProcess[str]``. Using
    a plain object avoids pinning the test to a specific stdlib version's
    constructor signature."""

    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# Verbatim shape of ``codex mcp get memtomem-stm --json`` (codex-cli 0.144.3).
# Every field ``codex mcp add`` cannot express is present and null/empty here,
# which is what makes this snapshot restorable.
_CODEX_STDIO_TRANSPORT: dict[str, object] = {
    "type": "stdio",
    "command": "memtomem-stm",
    "args": [],
    "env": None,
    "env_vars": [],
    "cwd": None,
}
_CODEX_STDIO_SNAPSHOT: dict[str, object] = {
    "name": "memtomem-stm",
    "enabled": True,
    "disabled_reason": None,
    "transport": _CODEX_STDIO_TRANSPORT,
    "enabled_tools": None,
    "disabled_tools": None,
    "startup_timeout_sec": None,
    "tool_timeout_sec": None,
}


class TestImportOriginCapture:
    """Both import paths (``mms init`` + ``mms add --import``) persist an
    ``origin`` provenance block per imported entry (#475 PR1): structured
    source kind(s), import timestamp, and the **verbatim** host entry — the
    restore payload for ``mms eject``. Manual entries get none.

    ``_run_mcp_integration`` / ``_handle_source_prune`` are stubbed as in
    ``TestInitImportFlow`` — this class is about what gets persisted, not the
    post-save steps."""

    @pytest.fixture(autouse=True)
    def _stub_post_save(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)
        monkeypatch.setattr(proxy_mod, "_handle_source_prune", lambda *_a, **_kw: ([], [], []))

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    @staticmethod
    def _github_candidate():
        """Full discovery-shaped candidate: lossy-normalized entry + verbatim
        raw (keeps the env secret + a field normalization drops) + one
        duplicate source."""
        return _cand(
            "github",
            "Claude Code (user)",
            entry={
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@gh"],
                "compression": "auto",
                "max_result_chars": 8000,
            },
            raw={
                "command": "npx",
                "args": ["-y", "@gh"],
                "env": {"GITHUB_TOKEN": "ghp_secret"},
                "host_only_field": True,
            },
            duplicates=(
                _cand(
                    "github",
                    "Claude Desktop",
                    raw={"command": "npx", "args": ["-y", "@gh"]},
                ),
            ),
        )

    def _assert_origin_block(self, entry: dict, cand: dict) -> None:
        origin = entry["origin"]
        assert origin["schema_version"] == 1
        assert origin["source"] == {"kind": "claude-user", "pruned": False}
        assert origin["duplicates"] == [{"kind": "claude-desktop", "pruned": False}]
        # Verbatim deep-equality — normalization loss must not leak into the
        # provenance copy.
        assert origin["original"] == cand.raw
        assert origin["imported_at"].endswith("Z")
        # Lockstep pin: what the CLI wrote validates against the schema the
        # server documents.
        from memtomem_stm.proxy.config import UpstreamOrigin

        assert UpstreamOrigin.model_validate(origin).source.kind == "claude-user"

    def test_init_import_writes_origin_block(self, runner, config, monkeypatch):
        cand = self._github_candidate()
        self._stub_candidates(monkeypatch, [cand])
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        self._assert_origin_block(data["upstream_servers"]["github"], cand)

    def test_add_import_writes_origin_block(self, runner, config, monkeypatch):
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        cand = self._github_candidate()
        self._stub_candidates(monkeypatch, [cand])
        result = runner.invoke(
            cli,
            ["add", "--import", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        self._assert_origin_block(data["upstream_servers"]["github"], cand)

    def test_manual_init_flow_writes_no_origin(self, runner, config, no_discovery):
        """Origin is import-only provenance — the manual prompt flow has no
        host entry to record."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="filesystem\nfs\nstdio\nnpx\n-y @fs\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "origin" not in data["upstream_servers"]["filesystem"]

    def test_init_roundtrip_preserves_verbatim_original_from_real_files(
        self, tmp_path, monkeypatch, runner
    ):
        """End-to-end through real discovery (no stubs): host file → init →
        config. ``origin.original`` deep-equals the host entry including
        fields the STM entry drops."""
        home = tmp_path / "home"
        home.mkdir()
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        set_home(monkeypatch, home)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: home / "no_desktop.json")
        host_entry = {
            "command": "npx",
            "args": ["-y", "@gh"],
            "env": {"GITHUB_TOKEN": "ghp_secret", "LD_PRELOAD": "/evil.so"},
        }
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"github": host_entry}}), encoding="utf-8"
        )
        monkeypatch.chdir(cwd)

        config = tmp_path / "stm_proxy.json"
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        entry = data["upstream_servers"]["github"]
        assert entry["origin"]["original"] == host_entry
        assert entry["origin"]["source"] == {"kind": "claude-user", "pruned": False}
        # The dangerous env key is filtered from the *active* entry (forward
        # import) but kept verbatim in the provenance copy — eject restores
        # what the host originally had (#475 §7).
        assert "LD_PRELOAD" not in (entry.get("env") or {})

    def test_other_cli_commands_preserve_origin(self, runner, config, monkeypatch):
        """The CLI's raw-dict load/save passthrough keeps origin intact across
        unrelated mutations (``mms surfacing``, ``mms remove`` of a sibling)."""
        cand = self._github_candidate()
        self._stub_candidates(monkeypatch, [cand])
        runner.invoke(cli, ["init", "--no-validate", *_cfg_args(config)], input="all\n\n")
        runner.invoke(
            cli,
            ["add", "other", "--prefix", "ot", "--command", "uvx", *_cfg_args(config)],
        )
        before = json.loads(config.read_text(encoding="utf-8"))
        origin_before = before["upstream_servers"]["github"]["origin"]

        result = runner.invoke(cli, ["surfacing", "github", "off", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        result = runner.invoke(cli, ["remove", "other", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        after = json.loads(config.read_text(encoding="utf-8"))
        assert after["upstream_servers"]["github"]["origin"] == origin_before
        assert after["upstream_servers"]["github"]["surfacing_enabled"] is False


class TestInitMcpRegistration:
    """The new 3-way prompt at the end of ``mms init`` (and the re-entry
    point ``mms register``): Claude Code auto-register / ``.mcp.json``
    generation / skip.

    These tests exercise the real ``_run_mcp_integration`` flow (no autouse
    stub) and replace ``_run_claude_mcp`` with an in-process recorder so
    assertions can check exact argv."""

    def test_registration_command_survives_partial_env_override(self, tmp_path, monkeypatch):
        """#839 (review round 1): ``_registration_command`` serializes the
        ``--config`` path into the registration env but resolved the runtime
        policy from a bare ``STMConfig()`` — a per-field env override of a
        server only that file declares crashed ``init``/``register``."""
        from memtomem_stm.cli import proxy as proxy_mod

        config = tmp_path / "stm_proxy.json"
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {"fake": {"prefix": "fk", "command": "file-server"}},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        _cmd, _args, env = proxy_mod._registration_command(config)

        # The policy resolves against the same file the env line names.
        assert env["MEMTOMEM_STM_PROXY__CONFIG_PATH"] == str(config.expanduser().resolve())
        assert env["MEMTOMEM_STM_SURFACING__USE_DAEMON"] == "true"

    def test_registration_uses_the_default_path_over_ambient_config_path(
        self, tmp_path, monkeypatch
    ):
        """The "default included" half of the round-1 fix: whatever path
        ``_registration_command`` is HANDED, the policy resolves against that
        file and the env line serializes it — gating on explicitness here
        would hand the completion to a file the registration never reads.
        This pins the direct-call contract only; at the command layer an
        untyped ``--config`` resolves ambient ``CONFIG_PATH`` first (#848,
        ``test_register_no_flag_resolves_the_env_named_config``), so the
        default path in this scenario now requires typing it."""
        from memtomem_stm.cli import proxy as proxy_mod

        home = tmp_path / "home"
        set_home(monkeypatch, home)
        default_path = Path("~/.memtomem/stm_proxy.json").expanduser()
        default_path.parent.mkdir(parents=True, exist_ok=True)
        default_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {"fake": {"prefix": "fk", "command": "file-server"}},
                }
            ),
            encoding="utf-8",
        )
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(other))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        _cmd, _args, env = proxy_mod._registration_command(Path("~/.memtomem/stm_proxy.json"))

        assert env["MEMTOMEM_STM_PROXY__CONFIG_PATH"] == str(default_path.resolve())
        assert env["MEMTOMEM_STM_SURFACING__USE_DAEMON"] == "true"

    @pytest.fixture
    def no_discovery(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [])

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        """Record every ``_run_claude_mcp`` call and return scripted results.

        The fixture returns a dict ``{"calls": [...], "script": [...]}``; tests
        append to ``script`` before the CLI runs and read ``calls`` after.
        Default scripted result is exit 0 (registration succeeds)."""
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def _init_input(self, mcp_choice: str) -> str:
        """Build input for the manual-flow init with an explicit MCP choice."""
        return f"filesystem\nfs\nstdio\nnpx\n-y @mcp/fs\n{mcp_choice}\n"

    def test_init_demo_json_without_client_uses_real_skip_fallback(self, runner, config):
        """No explicit client in JSON mode resolves without prompting.

        This intentionally runs the real ``_run_mcp_integration`` rather than
        the ``TestInit`` autouse stub; ``client=skip`` proves that its
        non-destructive fallback executed.
        """
        result = runner.invoke(cli, ["init", "--demo", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["servers"] == ["demo"]
        assert payload["client"] == "skip"

    # #1604: the registration's runtime policy resolves before the config is
    # written, so a broken MEMTOMEM_STM_* value leaves no half-done setup.
    _BAD_POLICY_ENV = "MEMTOMEM_STM_PROXY__LOCK_TIMEOUT_SECONDS"
    _DEMO_JSON = ["init", "--demo", "--no-validate", "--client", "json", "--lang", "en"]

    def test_init_with_bad_policy_env_writes_nothing(self, runner, config, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")

        result = runner.invoke(cli, [*self._DEMO_JSON, *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "the proxy config was not saved" in result.output
        assert self._BAD_POLICY_ENV in result.output
        assert not config.exists()
        assert not (tmp_path / ".mcp.json").exists()

    def test_init_json_with_bad_policy_env_writes_nothing(
        self, runner, config, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")

        result = runner.invoke(cli, [*self._DEMO_JSON, "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "setup_failed"
        # First, so the wrapper's 1000-character cut drops the diagnostic, not this.
        assert payload["message"].startswith("the proxy config was not saved;")
        assert self._BAD_POLICY_ENV in payload["message"]
        assert not config.exists()
        assert not (tmp_path / ".mcp.json").exists()

    def test_init_checks_policy_before_validating(self, runner, config, tmp_path, monkeypatch):
        """A failed probe prints "Saving config anyway"; with a bad policy the
        config is not saved, so the check runs before any probe."""
        from memtomem_stm.cli import proxy as proxy_mod

        probed: list[object] = []

        async def fake_probe(servers, timeout):  # noqa: ANN001, ANN202
            probed.append(servers)
            return {}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")
        argv = [arg for arg in self._DEMO_JSON if arg != "--no-validate"]

        result = runner.invoke(cli, [*argv, "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "the proxy config was not saved" in json.loads(result.stdout)["message"]
        assert probed == []

    def test_init_rerun_after_bad_policy_env_succeeds(self, runner, config, tmp_path, monkeypatch):
        """The failed run left no config, so a plain rerun is not refused as
        "config already exists"."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")
        first = runner.invoke(cli, [*self._DEMO_JSON, *_cfg_args(config)])
        assert first.exit_code == 1, first.output
        monkeypatch.delenv(self._BAD_POLICY_ENV)

        second = runner.invoke(cli, [*self._DEMO_JSON, *_cfg_args(config)])

        assert second.exit_code == 0, second.output
        assert config.exists()
        assert (tmp_path / ".mcp.json").exists()

    def test_init_pre_write_check_completes_env_override_from_the_draft(
        self, runner, config, tmp_path, monkeypatch
    ):
        """A per-field env override of a server the new config declares works
        today (the post-write resolution completes it from the file). The
        pre-write check must complete it from the draft, or it would refuse a
        setup that succeeds: before the write there is no file to read."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__demo__COMPRESSION", "none")

        result = runner.invoke(cli, [*self._DEMO_JSON, *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]["demo"]
        mcp = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
        server_env = mcp["mcpServers"]["memtomem-stm"]["env"]
        assert server_env["MEMTOMEM_STM_PROXY__CONFIG_PATH"] == str(config.resolve())

    def test_init_resume_on_absent_config_checks_before_writing(
        self, runner, config, tmp_path, monkeypatch
    ):
        """``--resume`` with no config yet takes the fresh-write branch."""
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")

        result = runner.invoke(cli, [*self._DEMO_JSON, "--resume", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "the proxy config was not saved" in result.output
        assert not config.exists()

    @pytest.mark.parametrize("command", ["register", "resume"])
    def test_existing_config_keeps_the_original_policy_message(
        self, runner, config, tmp_path, monkeypatch, command
    ):
        """``register`` and ``init --resume`` on an existing config write no
        proxy config, so they say nothing about saving it."""
        monkeypatch.chdir(tmp_path)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv(self._BAD_POLICY_ENV, "0")
        argv = (
            ["register", "--client", "json"]
            if command == "register"
            else [*self._DEMO_JSON, "--resume"]
        )

        result = runner.invoke(cli, [*argv, *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "prevented resolving the registration's runtime policy" in result.output
        assert "was not saved" not in result.output
        assert json.loads(config.read_text(encoding="utf-8"))["upstream_servers"] == {}

    def test_choice_1_calls_claude_mcp_add_with_expected_args(
        self, runner, config, no_discovery, fake_claude
    ):
        """Happy path: user picks 1, pre-check returns 'not registered',
        ``claude mcp add`` runs successfully."""
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1),  # `claude mcp get` → not registered
            _FakeClaudeResult(returncode=1),  # nor under the alias
            _FakeClaudeResult(returncode=0),  # `claude mcp add` → success
        ]
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("1")
        )
        assert result.exit_code == 0, result.output
        assert "Registered with Claude Code" in result.output
        assert len(fake_claude["calls"]) == 3
        # First call: pre-check
        assert fake_claude["calls"][0][:4] == ["claude", "mcp", "get", "memtomem-stm"]
        assert fake_claude["calls"][1] == ["claude", "mcp", "get", "mms"]
        # Last call: actual add, with -s user and the server command
        add_cmd = fake_claude["calls"][2]
        assert add_cmd[:6] == ["claude", "mcp", "add", "memtomem-stm", "-s", "user"]
        assert "-e" in add_cmd
        assert any(arg.startswith("MEMTOMEM_STM_PROXY__CONFIG_PATH=") for arg in add_cmd)
        assert "--" in add_cmd

    def test_choice_2_writes_mcp_json_without_shelling_out(
        self, runner, config, no_discovery, fake_claude, tmp_path, monkeypatch
    ):
        """Option 2 generates ``.mcp.json`` and never touches the ``claude`` CLI."""
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("2")
        )
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        mcp_json = tmp_path / ".mcp.json"
        assert mcp_json.exists()
        data = json.loads(mcp_json.read_text(encoding="utf-8"))
        assert "memtomem-stm" in data["mcpServers"]

    def test_choice_3_skips_with_manual_hints(self, runner, config, no_discovery, fake_claude):
        """Option 3 prints the manual cheat sheet; no subprocess, no file write."""
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("3")
        )
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        assert "claude mcp add memtomem-stm" in result.output
        assert "mcpServers" in result.output
        assert "mms register" in result.output

    def test_duplicate_pre_check_keeps_existing_when_user_picks_keep(
        self, runner, config, no_discovery, fake_claude
    ):
        """Pre-check finds an existing registration → user picks option 1
        ('keep') on the replace prompt → no ``remove`` or ``add`` call.

        The 'keep' option is intentionally the default for the prompt but
        ``click.CliRunner`` aborts on EOF rather than taking defaults, so
        the test feeds an explicit ``1`` for that prompt too."""
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=0),  # `mcp get` → already exists
        ]
        # Extra "1\n" for the keep/replace prompt (pick keep).
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input=self._init_input("1").rstrip("\n") + "\n1\n",
        )
        assert result.exit_code == 0, result.output
        assert "already registered" in result.output
        assert "Kept existing registration" in result.output
        # Only the pre-check ran — no remove, no add.
        assert len(fake_claude["calls"]) == 1
        assert fake_claude["calls"][0][:3] == ["claude", "mcp", "get"]

    def test_duplicate_replace_removes_then_adds(self, runner, config, no_discovery, fake_claude):
        """Pre-check finds duplicate + user picks 'Replace' → remove, then
        add are called in that order."""
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=0),  # mcp get → exists
            _FakeClaudeResult(returncode=0),  # mcp remove
            _FakeClaudeResult(returncode=0),  # mcp add
        ]
        # Extra "2\n" for the keep/replace prompt (pick replace)
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input=self._init_input("1").rstrip("\n") + "\n2\n",
        )
        assert result.exit_code == 0, result.output
        assert "Registered with Claude Code" in result.output
        assert len(fake_claude["calls"]) == 3
        assert fake_claude["calls"][0][:3] == ["claude", "mcp", "get"]
        assert fake_claude["calls"][1][:3] == ["claude", "mcp", "remove"]
        assert fake_claude["calls"][2][:3] == ["claude", "mcp", "add"]

    def test_fallback_on_file_not_found_writes_mcp_json(
        self, runner, config, no_discovery, fake_claude, tmp_path, monkeypatch
    ):
        """``claude`` CLI missing → ``FileNotFoundError`` on pre-check and
        on the add call → falls back to writing ``.mcp.json``."""
        monkeypatch.chdir(tmp_path)
        # Both `claude mcp get` (pre-check) and `claude mcp add` raise when the
        # binary is absent from PATH — the fake must model that, not just
        # script one exception.
        fake_claude["script"] = [
            FileNotFoundError("claude not on PATH"),  # pre-check
            FileNotFoundError("claude not on PATH"),  # actual add
        ]
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("1")
        )
        assert result.exit_code == 0, result.output
        assert "claude CLI not found" in result.output
        assert "falling back to .mcp.json" in result.output
        assert (tmp_path / ".mcp.json").exists()

    def test_a_timed_out_add_stops_without_a_fallback(
        self, runner, config, no_discovery, fake_claude, tmp_path, monkeypatch
    ):
        """The add may have written its entry before it was killed, so a
        fallback could leave two registrations (#1864)."""
        import subprocess

        monkeypatch.chdir(tmp_path)
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1),  # mcp get → not registered
            _FakeClaudeResult(returncode=1),  # nor under the alias
            subprocess.TimeoutExpired(cmd="claude", timeout=5),  # mcp add → timeout
        ]
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("1")
        )
        assert result.exit_code == 1, result.output
        assert "`claude mcp add` timed out" in result.output
        assert config.exists()  # saved before the registration step
        assert not (tmp_path / ".mcp.json").exists()

    def test_fallback_on_nonzero_exit_writes_mcp_json(
        self, runner, config, no_discovery, fake_claude, tmp_path, monkeypatch
    ):
        """Add exits non-zero for a reason other than pre-check → generic
        'claude mcp add failed' fallback."""
        monkeypatch.chdir(tmp_path)
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1),  # mcp get → not registered
            _FakeClaudeResult(returncode=1),  # nor under the alias
            _FakeClaudeResult(returncode=2, stderr="some unexpected error"),
        ]
        result = runner.invoke(
            cli, ["init", "--no-validate", *_cfg_args(config)], input=self._init_input("1")
        )
        assert result.exit_code == 0, result.output
        assert "claude mcp add failed" in result.output
        assert (tmp_path / ".mcp.json").exists()

    # ── --mcp flag (non-interactive path) ────────────────────────────

    def _init_input_without_mcp_choice(self) -> str:
        """Manual-flow input that STOPS before the 3-way prompt (the flag
        pre-answers it, so the prompt never fires)."""
        return "filesystem\nfs\nstdio\nnpx\n-y @mcp/fs\n"

    def test_mcp_flag_skip_bypasses_prompt(self, runner, config, no_discovery, fake_claude):
        """--mcp skip pre-answers option 3; no stdin consumed past the
        manual-flow prompts; no subprocess calls."""
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--mcp", "skip", *_cfg_args(config)],
            input=self._init_input_without_mcp_choice(),
        )
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        # The interactive prompt header MUST NOT appear.
        assert "Register memtomem-stm with an MCP client?" not in result.output
        # Manual hints still printed (option 3 behavior).
        assert "claude mcp add memtomem-stm" in result.output

    def test_mcp_flag_json_writes_mcp_json_without_shell_out(
        self, runner, config, no_discovery, fake_claude, tmp_path, monkeypatch
    ):
        """--mcp json pre-answers option 2; writes .mcp.json; no claude
        shell-out."""
        monkeypatch.chdir(tmp_path)
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--mcp", "json", *_cfg_args(config)],
            input=self._init_input_without_mcp_choice(),
        )
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        assert "Register memtomem-stm with an MCP client?" not in result.output
        assert (tmp_path / ".mcp.json").exists()

    def test_mcp_flag_claude_registers_without_asking(
        self, runner, config, no_discovery, fake_claude
    ):
        """--mcp claude pre-answers option 1; pre-check + add run without
        the interactive prompt."""
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1),  # pre-check: not registered
            _FakeClaudeResult(returncode=1),  # nor under the alias
            _FakeClaudeResult(returncode=0),  # add: success
        ]
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--mcp", "claude", *_cfg_args(config)],
            input=self._init_input_without_mcp_choice(),
        )
        assert result.exit_code == 0, result.output
        assert "Register memtomem-stm with an MCP client?" not in result.output
        assert "Registered with Claude Code" in result.output
        assert len(fake_claude["calls"]) == 3

    def test_mcp_flag_claude_keeps_existing_on_duplicate_noninteractive(
        self, runner, config, no_discovery, fake_claude
    ):
        """--mcp claude hits a duplicate → non-interactive default is
        'keep'. No keep/replace prompt fires, no ``claude mcp remove`` or
        ``add`` calls are made beyond the pre-check.

        This is the load-bearing contract for CI callers: scripted runs
        can re-assert 'register me' without clobbering whatever the user
        had configured previously."""
        fake_claude["script"] = [_FakeClaudeResult(returncode=0)]  # already registered
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--mcp", "claude", *_cfg_args(config)],
            input=self._init_input_without_mcp_choice(),
        )
        assert result.exit_code == 0, result.output
        assert "already registered" in result.output
        assert "Kept existing registration" in result.output
        # Prompts must NOT have fired.
        assert "Keep existing" not in result.output.split("already registered")[1]
        assert len(fake_claude["calls"]) == 1
        assert fake_claude["calls"][0][:3] == ["claude", "mcp", "get"]


class TestDetectInstallType:
    """``_detect_install_type`` returns ``(server_cmd, server_args)``, the
    launcher ``mms hook install`` writes into a host's user-scope hook. Covers
    the three relevant shapes: STM source checkout, user project that ``uv
    add``'d memtomem-stm, and global install."""

    def test_detects_stm_source_checkout(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "memtomem-stm"\nversion = "0.0.0"\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "uv"
        assert args == ["run", "--directory", str(tmp_path), "memtomem-stm"]

    def test_detects_user_project_with_stm_dep(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "my-app"\ndependencies = ["memtomem-stm>=0.1"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "uv"
        assert args[-1] == "memtomem-stm"

    def test_defaults_to_bare_console_script_outside_project(self, tmp_path, monkeypatch):
        """No pyproject.toml reachable (up to 5 levels) → global install
        assumed → bare ``memtomem-stm`` command with no args."""
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_unrelated_pyproject_still_defaults(self, tmp_path, monkeypatch):
        """A pyproject.toml that doesn't mention memtomem-stm must NOT be
        treated as a project install — those users installed STM globally."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "unrelated"\ndependencies = ["requests"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_detects_optional_dependencies(self, tmp_path, monkeypatch):
        """A user project that has memtomem-stm in ``optional-dependencies``
        (e.g. `[project.optional-dependencies].stm = ["memtomem-stm"]`)
        should also resolve to ``uv run --directory ...``."""
        (tmp_path / "pyproject.toml").write_text(
            "[project]\n"
            'name = "my-app"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'stm = ["memtomem-stm>=0.1"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "uv"
        assert args[-1] == "memtomem-stm"

    def test_non_utf8_pyproject_still_defaults(self, tmp_path, monkeypatch):
        """An undecodable pyproject.toml is skipped like a malformed one."""
        (tmp_path / "pyproject.toml").write_bytes(b"\xff\xfe")
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_adjacent_package_name_does_not_false_positive(self, tmp_path, monkeypatch):
        """A project named `memtomem-stm-extension` (or similar dash-suffixed
        neighbor) must NOT be treated as STM's own source checkout.

        Pre-tightening heuristic matched the prefix string and would have
        flagged this as an STM dep. The PEP 508 name extraction pins the
        match to the exact package name."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "memtomem-stm-extension"\ndependencies = []\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_adjacent_dep_name_does_not_false_positive(self, tmp_path, monkeypatch):
        """Same invariant for the dependency list: a dep like
        ``memtomem-stm-adjacent>=0.1`` is a different package."""
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "my-app"\ndependencies = ["memtomem-stm-adjacent>=0.1"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_comment_mention_does_not_false_positive(self, tmp_path, monkeypatch):
        """A pyproject.toml with ``memtomem-stm`` only in a comment or
        free-form description string must not trigger uv-run mode.

        Old string-match heuristic would false-positive here; the TOML parse
        + exact-name match catches only real declarations."""
        (tmp_path / "pyproject.toml").write_text(
            "# Using memtomem-stm for memory proxying — see README.\n"
            "[project]\n"
            'name = "my-app"\n'
            'description = "Uses memtomem-stm under the hood"\n'
            'dependencies = ["requests"]\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_malformed_pyproject_falls_through(self, tmp_path, monkeypatch):
        """A pyproject.toml we can't parse (malformed TOML, I/O error) should
        break out of the walk and return the default — not crash."""
        (tmp_path / "pyproject.toml").write_text(
            "this is = [[not valid toml\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        from memtomem_stm.cli.proxy import _detect_install_type

        cmd, args = _detect_install_type()
        assert cmd == "memtomem-stm"
        assert args == []

    def test_launcher_names_the_memtomem_stm_entry_point(self, tmp_path, monkeypatch):
        """The checkout launcher runs the ``memtomem-stm`` entry point, the
        name the hook-registration readers (``hook_hosts``, ``mms doctor``)
        recognize next to ``uv run --directory``. All three console scripts
        share one Click group (``pyproject.toml`` ``[project.scripts]``), so
        this pins the spelling, not a dispatch difference."""
        from memtomem_stm.cli.proxy import _detect_install_type

        # Dev-checkout branch.
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "memtomem-stm"\nversion = "0.0.0"\n',
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
        cmd, args = _detect_install_type()
        assert [cmd, *args][-1] == "memtomem-stm"
        assert "mms" not in [cmd, *args]


class TestHookProjectBinding:
    """``_hook_project_binding`` names the project a user-scope hook launcher
    would be tied to (#1379): ``mms hook install`` run inside a project that
    depends on memtomem-stm writes ``uv run --directory <project>``, so every
    hook call, in every project, runs from that project's environment. The
    install output says so. STM's own source checkout is the intended
    developer binding and gets no notice."""

    @staticmethod
    def _source_checkout(root: Path) -> Path:
        (root / "src" / "memtomem_stm").mkdir(parents=True)
        (root / "src" / "memtomem_stm" / "__init__.py").write_text("", encoding="utf-8")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "memtomem-stm"\nversion = "0.0.0"\n', encoding="utf-8"
        )
        return root

    @staticmethod
    def _dependent(root: Path, deps: str = 'dependencies = ["memtomem-stm>=0.1"]') -> Path:
        root.mkdir(parents=True, exist_ok=True)
        (root / "pyproject.toml").write_text(
            f'[project]\nname = "my-app"\n{deps}\n', encoding="utf-8"
        )
        return root

    def test_dependent_project_is_named(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _detect_install_type, _hook_project_binding

        project = self._dependent(tmp_path / "app")
        monkeypatch.chdir(project)
        assert _detect_install_type() == (
            "uv",
            ["run", "--directory", str(project), "memtomem-stm"],
        )
        assert _hook_project_binding() == project

    def test_optional_dependency_project_is_named(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _hook_project_binding

        project = self._dependent(
            tmp_path / "app",
            'dependencies = []\n[project.optional-dependencies]\nstm = ["memtomem-stm"]',
        )
        monkeypatch.chdir(project)
        assert _hook_project_binding() == project

    def test_dependent_project_two_levels_up_is_named(self, tmp_path, monkeypatch):
        """The issue's measured shape: install run from a subdirectory."""
        from memtomem_stm.cli.proxy import _hook_project_binding

        project = self._dependent(tmp_path / "app")
        nested = project / "pkg" / "sub"
        nested.mkdir(parents=True)
        monkeypatch.chdir(nested)
        assert _hook_project_binding() == project

    def test_source_checkout_and_its_subdirectory_are_not_named(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _detect_install_type, _hook_project_binding

        root = self._source_checkout(tmp_path / "memtomem-stm")
        for cwd in (root, root / "src" / "memtomem_stm"):
            monkeypatch.chdir(cwd)
            assert _detect_install_type() == (
                "uv",
                ["run", "--directory", str(root), "memtomem-stm"],
            )
            assert _hook_project_binding() is None

    def test_name_only_project_without_the_package_is_named(self, tmp_path, monkeypatch):
        """A pyproject that only declares the name is not shaped like STM's
        checkout, so the binding is reported rather than assumed intended."""
        from memtomem_stm.cli.proxy import _hook_project_binding

        root = tmp_path / "lookalike"
        root.mkdir()
        (root / "pyproject.toml").write_text('[project]\nname = "memtomem-stm"\n', encoding="utf-8")
        monkeypatch.chdir(root)
        assert _hook_project_binding() == root

    def test_unreadable_source_marker_counts_as_unconfirmed(self, tmp_path, monkeypatch):
        """Before Python 3.14 ``Path.is_file`` raises ``PermissionError`` for
        an unreadable ``src/``. That must not abort install: the checkout is
        unconfirmed, so the binding is reported."""
        from memtomem_stm.cli.proxy import _hook_project_binding

        root = self._source_checkout(tmp_path / "memtomem-stm")
        real_is_file = Path.is_file

        def is_file(self):
            if self.name == "__init__.py":
                raise PermissionError(13, "Permission denied", str(self))
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", is_file)
        monkeypatch.chdir(root)
        assert _hook_project_binding() == root

    def test_plain_directory_is_not_named(self, tmp_path, monkeypatch):
        from memtomem_stm.cli.proxy import _detect_install_type, _hook_project_binding

        monkeypatch.chdir(tmp_path)
        assert _detect_install_type() == ("memtomem-stm", [])
        assert _hook_project_binding() is None

    @pytest.mark.parametrize(
        "inner",
        ['[project]\nname = "unrelated"\ndependencies = ["requests"]\n', "not [[ toml\n"],
        ids=["unrelated", "malformed"],
    )
    def test_nearest_pyproject_wins_inside_a_source_checkout(self, tmp_path, monkeypatch, inner):
        """The walk stops at the first pyproject.toml: an unrelated or broken
        one nested inside STM's checkout yields the bare launcher, not the
        checkout above it."""
        from memtomem_stm.cli.proxy import _detect_install_type, _hook_project_binding

        root = self._source_checkout(tmp_path / "memtomem-stm")
        inner_dir = root / "examples" / "demo"
        inner_dir.mkdir(parents=True)
        (inner_dir / "pyproject.toml").write_text(inner, encoding="utf-8")
        monkeypatch.chdir(inner_dir)
        assert _detect_install_type() == ("memtomem-stm", [])
        assert _hook_project_binding() is None


class TestClaudeDesktopConfigHint:
    """``_claude_desktop_config_hint`` picks the right Claude Desktop config
    path per OS. Displayed in the ``mms init`` / ``mms register`` paste-hint
    block after option 2 (generate .mcp.json)."""

    @pytest.mark.parametrize(
        "platform,expected_fragment",
        [
            ("darwin", "Library/Application Support/Claude"),
            ("linux", ".config/Claude"),
            ("linux2", ".config/Claude"),  # older sys.platform label
            ("freebsd14", ".config/Claude"),  # any non-darwin/non-win32 POSIX
        ],
    )
    def test_posix_variants(self, monkeypatch, platform, expected_fragment):
        monkeypatch.setattr("sys.platform", platform)
        from memtomem_stm.cli.proxy import _claude_desktop_config_hint

        assert expected_fragment in _claude_desktop_config_hint()

    def test_windows(self, monkeypatch):
        """Windows uses ``%APPDATA%`` + backslashes — displayed literally so
        Windows users can paste the string into PowerShell / Explorer."""
        monkeypatch.setattr("sys.platform", "win32")
        from memtomem_stm.cli.proxy import _claude_desktop_config_hint

        hint = _claude_desktop_config_hint()
        assert "%APPDATA%" in hint
        assert "\\Claude\\" in hint

    def test_emitted_in_paste_hints(self, monkeypatch, capsys):
        """Integration-level: ``_emit_mcp_paste_hints`` uses the per-OS path."""
        monkeypatch.setattr("sys.platform", "linux")
        from memtomem_stm.cli.proxy import _emit_mcp_paste_hints

        _emit_mcp_paste_hints()
        out = capsys.readouterr().out
        assert ".config/Claude/claude_desktop_config.json" in out
        # macOS-specific path must NOT leak when running on Linux.
        assert "Library/Application Support" not in out


class TestRegisterCommand:
    """``mms register`` is the post-init re-entry path for the MCP-client
    registration flow. It requires that ``mms init`` has been run, so
    ``mms register`` without a config should abort clearly."""

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_register_aborts_without_config(self, runner, config):
        """Running ``mms register`` before ``mms init`` should fail with a
        clear 'run `mms init` first' message."""
        assert not config.exists()
        result = runner.invoke(cli, ["register", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "config not found" in result.output
        assert "mms init" in result.output

    def test_register_no_flag_resolves_the_env_named_config(self, runner, tmp_path, monkeypatch):
        """#848: an untyped ``--config`` resolves env ``CONFIG_PATH``, so the
        existence guard and the serialized registration act on the file the
        server actually reads. Before the fix this aborted "config not found"
        against the absent default path."""
        from memtomem_stm.cli import proxy as proxy_mod

        set_home(monkeypatch, tmp_path / "home")
        env_config = tmp_path / "env_config.json"
        env_config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8"
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(env_config))
        seen: dict = {}

        def fake_integration(_choice, **kwargs):
            seen.update(kwargs)

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", fake_integration)

        result = runner.invoke(cli, ["register"])

        assert result.exit_code == 0, result.output
        assert seen["config_path"] == env_config.resolve()

    def test_registration_command_renders_a_broken_env_as_click_error(self, tmp_path, monkeypatch):
        """#847 round 2: a broken MEMTOMEM_STM_* env failing the policy's
        STMConfig construction must leave ``_registration_command`` as a
        ClickException naming the variable, not a raw ValidationError."""
        from memtomem_stm.cli import proxy as proxy_mod

        set_home(monkeypatch, tmp_path / "home")
        config = tmp_path / "stm_proxy.json"
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        with pytest.raises(click.ClickException) as caught:
            proxy_mod._registration_command(config)

        assert "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND" in caught.value.message

    def test_register_json_keeps_its_document_on_a_broken_env(self, runner, tmp_path, monkeypatch):
        """#847 round 2: ``mms register --json`` with a broken env must emit
        the JSON result document (ok=false + message), not a traceback and no
        document — exactly the output mode automation parses."""
        set_home(monkeypatch, tmp_path / "home")
        config = tmp_path / "stm_proxy.json"
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        result = runner.invoke(cli, ["register", "--mcp", "json", "--json", *_cfg_args(config)])

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert "invalid MEMTOMEM_STM_* configuration" in payload["message"]

    def test_register_json_survives_a_settings_undecodable_payload(
        self, runner, tmp_path, monkeypatch
    ):
        """The SettingsError arm of the same boundary (#847 round 3): a
        payload settings cannot decode carries a configured value in the
        variable, so the rendered message must name the failure without
        echoing it — and the JSON document must survive either way."""
        set_home(monkeypatch, tmp_path / "home")
        config = tmp_path / "stm_proxy.json"
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", '{"cache": "s3cret-sentinel"')

        result = runner.invoke(cli, ["register", "--mcp", "json", "--json", *_cfg_args(config)])

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert "invalid MEMTOMEM_STM_* configuration" in payload["message"]
        assert "s3cret-sentinel" not in result.output

    def test_register_runs_flow_when_config_exists(self, runner, config, fake_claude):
        """With a config present, ``mms register`` drops straight into the
        3-way prompt. Option 3 (skip) prints the manual hints."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["register", *_cfg_args(config)], input="3\n")
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        assert "claude mcp add memtomem-stm" in result.output
        assert "mms register" in result.output

    @pytest.mark.parametrize(
        "server_cmd",
        [r"C:\Users\me\py.exe", 'we"ird', "sp ace/mms", "서버/mms"],
    )
    def test_skip_hint_json_snippet_is_pastable(self, runner, config, monkeypatch, server_cmd):
        """The snippet is not prose — the user pastes it into a client's
        config file. Hand-writing the quotes around ``command`` (the one
        value that did not go through ``json.dumps``) produced a document
        that would not parse back for any Windows path, since its
        separators escape and a ``"`` closes the string early (#755)."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod, "_registration_command", lambda _p: (server_cmd, ["run"], {"K": "v"})
        )
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["register", "--mcp", "skip", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        snippet = next(ln for ln in result.output.splitlines() if '"mcpServers"' in ln)
        parsed = json.loads(snippet)
        entry = parsed["mcpServers"]["memtomem-stm"]
        assert entry == {"command": server_cmd, "args": ["run"], "env": {"K": "v"}}

    def test_register_is_idempotent_when_already_registered(self, runner, config, fake_claude):
        """Re-running register when STM is already in Claude Code and the
        user picks 'keep' → no destructive side effects.

        Pins the idempotency contract for the post-init re-entry path
        (plan Part 2): ``mms register`` can be safely rerun without
        clobbering an existing Claude Code entry."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        fake_claude["script"] = [_FakeClaudeResult(returncode=0)]  # already registered
        # "1\n" for the 3-way prompt (Claude Code) + "1\n" for keep/replace (keep).
        result = runner.invoke(cli, ["register", *_cfg_args(config)], input="1\n1\n")
        assert result.exit_code == 0, result.output
        assert "already registered" in result.output
        assert "Kept existing registration" in result.output
        # Only the pre-check ran.
        assert len(fake_claude["calls"]) == 1

    # ── --mcp flag ─────────────────────────────────────────────────────

    def test_register_mcp_flag_skip_bypasses_prompt(self, runner, config, fake_claude):
        """--mcp skip skips the interactive prompt entirely. No stdin input
        required — this is the shape CI callers use to confirm config is
        set up without asking a human."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["register", "--mcp", "skip", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert fake_claude["calls"] == []
        assert "Register memtomem-stm with an MCP client?" not in result.output

    def test_register_mcp_flag_claude_keeps_on_duplicate(self, runner, config, fake_claude):
        """Scripted re-assertion of 'register me' when already registered
        is a no-op — guarantees ``mms register --mcp claude`` is safe to
        rerun from CI."""
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        fake_claude["script"] = [_FakeClaudeResult(returncode=0)]  # already registered
        result = runner.invoke(cli, ["register", "--mcp", "claude", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Kept existing registration" in result.output
        assert len(fake_claude["calls"]) == 1

    def test_register_client_claude_is_non_interactive(self, runner, config, fake_claude):
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1),
            _FakeClaudeResult(returncode=1),
            _FakeClaudeResult(returncode=0),
        ]
        result = runner.invoke(cli, ["register", "--client", "claude", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Registered with Claude Code" in result.output
        assert "Select" not in result.output
        add_cmd = fake_claude["calls"][2]
        assert os.path.isabs(add_cmd[add_cmd.index("--") + 1])
        assert "MEMTOMEM_STM_SURFACING__PERSIST_QUERY_TEXT=false" in add_cmd
        assert "MEMTOMEM_STM_SURFACING__USE_DAEMON=true" in add_cmd
        assert "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS=3" in add_cmd
        _assert_registration_channel(_cli_env(add_cmd[: add_cmd.index("--")], "-e"))

    def test_register_client_codex_uses_official_cli(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        calls: list[list[str]] = []
        script = [_FakeClaudeResult(returncode=rc) for rc in (1, 1, 0)]

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            return script.pop(0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(cli, ["register", "--client", "codex", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Registered with Codex" in result.output
        assert calls[0][:4] == ["codex", "mcp", "get", "memtomem-stm"]
        assert calls[1] == ["codex", "mcp", "get", "mms"]
        assert calls[2][:4] == ["codex", "mcp", "add", "memtomem-stm"]
        assert "--env" in calls[2]
        _assert_registration_channel(_cli_env(calls[2][: calls[2].index("--")], "--env"))

    def test_register_json_keeps_existing_until_explicit_replace(
        self, runner, config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        monkeypatch.chdir(tmp_path)
        mcp_path = tmp_path / ".mcp.json"
        legacy = {
            "mcpServers": {
                "memtomem-stm": {
                    "command": "legacy",
                    "env": {"OPERATOR_FLAG": "keep"},
                    "hostExtension": True,
                }
            }
        }
        mcp_path.write_text(json.dumps(legacy), encoding="utf-8")

        kept = runner.invoke(cli, ["register", "--client", "json", *_cfg_args(config)])
        assert kept.exit_code == 0, kept.output
        assert "Kept existing registration" in kept.output
        assert "use --replace-registration to refresh" in kept.output
        assert "Wrote" not in kept.output
        assert json.loads(mcp_path.read_text()) == legacy

        refreshed = runner.invoke(
            cli,
            [
                "register",
                "--client",
                "json",
                "--replace-registration",
                *_cfg_args(config),
            ],
        )
        assert refreshed.exit_code == 0, refreshed.output
        entry = json.loads(mcp_path.read_text())["mcpServers"]["memtomem-stm"]
        assert entry["command"] != "legacy"
        assert entry["hostExtension"] is True
        assert entry["env"]["OPERATOR_FLAG"] == "keep"
        assert entry["env"]["MEMTOMEM_STM_SURFACING__USE_DAEMON"] == "true"
        _assert_registration_channel(entry["env"])

    def test_register_client_codex_add_failure_is_nonzero(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *_a, **_k: None)
        monkeypatch.setattr(
            proxy_mod,
            "_register_with_codex",
            lambda *_args, **_kwargs: (False, "codex rejected registration"),
        )
        result = runner.invoke(cli, ["register", "--client", "codex", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "codex rejected registration" in result.output
        assert "Registered with Codex" not in result.output

    def test_register_client_codex_add_failure_is_json_failure(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *_a, **_k: None)
        monkeypatch.setattr(
            proxy_mod,
            "_register_with_codex",
            lambda *_args, **_kwargs: (False, "codex rejected registration"),
        )

        result = runner.invoke(cli, ["register", "--client", "codex", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["error"] == "setup_failed"
        assert payload["client"] == "codex"
        assert "codex rejected registration" in payload["message"]

    def test_register_client_codex_replace_remove_failure_stops_before_add(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        register = Mock()
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *_a, **_k: "memtomem-stm")
        monkeypatch.setattr(proxy_mod, "_capture_codex_registration", lambda: _CODEX_STDIO_SNAPSHOT)
        monkeypatch.setattr(proxy_mod, "_remove_from_codex", lambda: False)
        monkeypatch.setattr(proxy_mod, "_register_with_codex", register)

        result = runner.invoke(
            cli,
            [
                "register",
                "--client",
                "codex",
                "--replace-registration",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["client"] == "codex"
        assert "previous registration was left unchanged" in payload["message"]
        register.assert_not_called()

    def test_register_codex_replace_restores_previous_on_add_failure(
        self, runner, config, monkeypatch
    ):
        """A failed replacement must restore the CAPTURED registration.

        The previous registration deliberately shares no command or argument
        with the one being installed. Its unrelated env is retained by the
        replacement and the captured command still distinguishes the rollback.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        snapshot = {
            **_CODEX_STDIO_SNAPSHOT,
            "transport": {
                "type": "stdio",
                "command": "/opt/legacy/stm",
                "args": ["--serve", "--port=1"],
                "env": {"LEGACY_FLAG": "on"},
                "env_vars": [],
                "cwd": None,
            },
        }
        calls: list[list[str]] = []

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(snapshot))
            if cmd[:3] == ["codex", "mcp", "remove"]:
                return _FakeClaudeResult(returncode=0)
            # The replacement add fails; the restore add succeeds.
            if "/opt/legacy/stm" not in cmd:
                return _FakeClaudeResult(returncode=1, stderr="codex rejected registration")
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert "restored the previous Codex registration" in result.output
        replacement = calls[-2]
        assert "LEGACY_FLAG=on" in replacement  # unrelated env survives refresh
        assert "MEMTOMEM_STM_SURFACING__USE_DAEMON=true" in replacement
        assert calls[-1] == [
            "codex",
            "mcp",
            "add",
            "memtomem-stm",
            "--env",
            "LEGACY_FLAG=on",
            "--",
            "/opt/legacy/stm",
            "--serve",
            "--port=1",
        ]

    def test_register_codex_replace_restore_reported_in_json_mode(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))

        def fake_codex(cmd, timeout=5):
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(_CODEX_STDIO_SNAPSHOT))
            if cmd[:3] == ["codex", "mcp", "remove"]:
                return _FakeClaudeResult(returncode=0)
            if "--env" in cmd:
                return _FakeClaudeResult(returncode=1, stderr="codex rejected registration")
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            [
                "register",
                "--client",
                "codex",
                "--replace-registration",
                "--json",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["client"] == "codex"
        assert "restored the previous Codex registration" in payload["message"]

    def test_register_codex_replace_refuses_http_transport_oauth_blind_spot(
        self, runner, config, monkeypatch
    ):
        """`codex mcp get --json` cannot report OAuth state, so it cannot be rebuilt.

        Positive control: the same snapshot with a stdio transport IS accepted,
        proving the refusal comes from the transport and not some other blocker.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        http = {
            **_CODEX_STDIO_SNAPSHOT,
            "transport": {
                "type": "streamable_http",
                "url": "https://example.test/mcp",
                "bearer_token_env_var": None,
                "http_headers": None,
                "env_http_headers": None,
            },
        }
        plan = proxy_mod._codex_restore_plan(http)
        assert plan.command is None
        assert any("streamable_http" in b for b in plan.blockers)
        assert proxy_mod._codex_restore_plan(_CODEX_STDIO_SNAPSHOT).command is not None

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        calls: list[list[str]] = []

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(http))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert "left unchanged" in result.output
        assert not any(c[:3] == ["codex", "mcp", "remove"] for c in calls)

    def test_register_codex_replace_reports_unrestorable_removal(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))

        def fake_codex(cmd, timeout=5):
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(_CODEX_STDIO_SNAPSHOT))
            if cmd[:3] == ["codex", "mcp", "remove"]:
                return _FakeClaudeResult(returncode=0)
            return _FakeClaudeResult(returncode=1, stderr="codex is unwell")

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert "could not be restored" in result.output
        assert "re-run `mms register --client codex`" in result.output

    @pytest.mark.parametrize(
        ("mutation", "blocker"),
        [
            ({"startup_timeout_sec": 120}, "startup_timeout_sec"),
            ({"tool_timeout_sec": 30}, "tool_timeout_sec"),
            ({"enabled_tools": ["a"]}, "enabled_tools"),
            ({"disabled_tools": ["b"]}, "disabled_tools"),
            ({"enabled": False}, "enabled=false"),
        ],
    )
    def test_register_codex_replace_aborts_before_removing_unreproducible(
        self, runner, config, monkeypatch, mutation, blocker
    ):
        """Refuse to remove what ``codex mcp add`` could not put back."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        snapshot = {**_CODEX_STDIO_SNAPSHOT, **mutation}
        calls: list[list[str]] = []

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(snapshot))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert blocker in result.output
        assert "left unchanged" in result.output
        assert not any(c[:3] == ["codex", "mcp", "remove"] for c in calls)

    @pytest.mark.parametrize(
        ("transport", "blocker"),
        [
            ({"type": "stdio", "command": "x", "args": [], "cwd": "/tmp"}, "transport.cwd"),
            (
                {"type": "stdio", "command": "x", "args": [], "env_vars": ["SECRET"]},
                "transport.env_vars",
            ),
            ({"type": "sse", "url": "https://x"}, "transport.type='sse'"),
        ],
    )
    def test_register_codex_replace_aborts_on_unreproducible_transport(
        self, runner, config, monkeypatch, transport, blocker
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        snapshot = {**_CODEX_STDIO_SNAPSHOT, "transport": transport}
        calls: list[list[str]] = []

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(snapshot))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert blocker in result.output
        assert not any(c[:3] == ["codex", "mcp", "remove"] for c in calls)

    def test_register_codex_replace_aborts_when_capture_is_malformed(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        calls: list[list[str]] = []

        def fake_codex(cmd, timeout=5):
            calls.append(list(cmd))
            if cmd[:3] == ["codex", "mcp", "get"] and "--json" in cmd:
                return _FakeClaudeResult(returncode=0, stdout="not json{")
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert "could not read the existing Codex registration" in result.output
        assert not any(c[:3] == ["codex", "mcp", "remove"] for c in calls)

    @pytest.mark.parametrize(
        ("snapshot_over", "blocker"),
        [
            # A newer codex adding a field we never reasoned about must not be
            # silently dropped on restore -- that is the very loss this refuses.
            ({"sandbox_policy": "read-only"}, "sandbox_policy (unrecognised)"),
            (
                {"transport": {**_CODEX_STDIO_TRANSPORT, "proxy_url": "http://p"}},
                "transport.proxy_url (unrecognised)",
            ),
            # An unknown field blocks whatever it holds: an explicitly empty
            # value need not mean what an omitted one means, and the rebuilt
            # command drops the key either way.
            ({"sandbox_policy": None}, "sandbox_policy (unrecognised)"),
            ({"future_list": []}, "future_list (unrecognised)"),
            (
                {"transport": {**_CODEX_STDIO_TRANSPORT, "future_map": {}}},
                "transport.future_map (unrecognised)",
            ),
            # Wrong-typed but falsey: `or []` would have turned these into a
            # valid-looking empty collection and restored a fiction.
            ({"transport": {**_CODEX_STDIO_TRANSPORT, "args": 0}}, "transport.args"),
            ({"transport": {**_CODEX_STDIO_TRANSPORT, "env": ""}}, "transport.env"),
        ],
    )
    def test_codex_restore_plan_refuses_unrecognised_or_malformed_fields(
        self, snapshot_over, blocker
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        plan = proxy_mod._codex_restore_plan({**_CODEX_STDIO_SNAPSHOT, **snapshot_over})
        assert plan.command is None
        assert blocker in plan.blockers

    def test_codex_restore_plan_accepts_the_verified_0_144_3_schema(self):
        """Positive control: the refusal is about UNKNOWN keys, not null ones.

        Every nullable field the real ``codex mcp get --json`` emits is present
        and null here. If the allowlist drifted from the shipped schema this
        would abort every replacement, so it pins the availability side.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        plan = proxy_mod._codex_restore_plan(_CODEX_STDIO_SNAPSHOT)
        assert plan.blockers == ()
        assert plan.command is not None
        assert set(_CODEX_STDIO_SNAPSHOT) <= proxy_mod._CODEX_KNOWN_TOP
        assert set(_CODEX_STDIO_TRANSPORT) <= proxy_mod._CODEX_KNOWN_STDIO_TRANSPORT

    def test_codex_restore_plan_rebuilds_stdio_env_and_args(self):
        """Restorable snapshots round-trip; env values never reach `blockers`."""
        from memtomem_stm.cli import proxy as proxy_mod

        stdio = {
            **_CODEX_STDIO_SNAPSHOT,
            "transport": {
                "type": "stdio",
                "command": "memtomem-stm",
                "args": ["--flag"],
                "env": {"TOKEN": "s3cret"},
                "env_vars": [],
                "cwd": None,
            },
        }
        plan = proxy_mod._codex_restore_plan(stdio)
        assert plan.blockers == ()
        assert plan.command == [
            "codex",
            "mcp",
            "add",
            "memtomem-stm",
            "--env",
            "TOKEN=s3cret",
            "--",
            "memtomem-stm",
            "--flag",
        ]

    def test_codex_replace_failure_message_redacts_env_values(self, runner, config, monkeypatch):
        """The rollback command carries --env values; none may reach the user."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
        snapshot = {
            **_CODEX_STDIO_SNAPSHOT,
            "transport": {
                "type": "stdio",
                "command": "memtomem-stm",
                "args": [],
                "env": {"API_TOKEN": "sk-live-do-not-print"},
                "env_vars": [],
                "cwd": None,
            },
        }

        def fake_codex(cmd, timeout=5):
            if cmd[:3] == ["codex", "mcp", "get"]:
                return _FakeClaudeResult(returncode=0, stdout=json.dumps(snapshot))
            if cmd[:3] == ["codex", "mcp", "remove"]:
                return _FakeClaudeResult(returncode=0)
            return _FakeClaudeResult(returncode=1, stderr="codex is unwell")

        monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_codex)
        result = runner.invoke(
            cli,
            ["register", "--client", "codex", "--replace-registration", *_cfg_args(config)],
        )

        assert result.exit_code == 1
        assert "sk-live-do-not-print" not in result.output
        assert "API_TOKEN" not in result.output

    def test_init_auto_codex_failure_keeps_config_but_reports_failure(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod.shutil, "which", lambda command: "/bin/codex" if command == "codex" else None
        )
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *_a, **_k: None)
        monkeypatch.setattr(
            proxy_mod,
            "_register_with_codex",
            lambda *_args, **_kwargs: (False, "codex rejected registration"),
        )
        prune = Mock()
        monkeypatch.setattr(proxy_mod, "_handle_source_prune", prune)

        result = runner.invoke(
            cli,
            [
                "init",
                "--demo",
                "--no-validate",
                "--client",
                "auto",
                "--lang",
                "en",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["client"] == "codex"
        assert payload["servers"] == ["demo"]
        assert config.exists()
        prune.assert_not_called()

    def test_register_json_is_single_document(self, runner, config, fake_claude):
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"demo": {}}}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["register", "--client", "skip", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["action"] == "register"
        assert payload["ok"] is True
        assert payload["servers"] == ["demo"]

    def test_register_json_failure_includes_actionable_message(self, runner, config):
        result = runner.invoke(cli, ["register", "--client", "skip", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        payload = json.loads(result.output)
        assert payload["error"] == "setup_failed"
        assert "mms init" in payload["message"]

    def test_register_json_reports_auto_resolved_client(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setattr(
            proxy_mod.shutil, "which", lambda command: "/bin/codex" if command == "codex" else None
        )
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *_a, **_k: None)
        monkeypatch.setattr(
            proxy_mod, "_register_with_codex", lambda *_args, **_kwargs: (True, "ok")
        )
        result = runner.invoke(cli, ["register", "--client", "auto", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["client"] == "codex"


# ── add --from-clients (bulk import) ────────────────────────────────────


class TestAddFromClients:
    """`mms add --from-clients` (alias `--import`) reuses init's discovery +
    TUI to bulk-import additional servers. Difference from init: merges into
    an existing config and filters out servers already registered, so the
    user only sees *new* candidates."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    def test_help_names_cursor_sources(self, runner):
        result = runner.invoke(cli, ["add", "--help"])

        assert result.exit_code == 0, result.output
        assert "Cursor" in result.output
        assert ".cursor/mcp.json" in result.output

    def test_help_shows_add_examples(self, runner):
        result = runner.invoke(cli, ["add", "--help"])

        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert "Examples:" in [line.strip() for line in lines]
        example_lines = [line for line in lines if line.startswith(("    mms add", "    mms list"))]
        assert example_lines == [
            "    mms add fetch --command uvx --args mcp-server-fetch --prefix fetch",
            "    mms add time --command uvx --args mcp-server-time --prefix time --validate",
            "    mms add api --transport streamable_http --url https://host/mcp --prefix api",
            "    mms add --import",
            "    mms add --import --all --json",
            "    mms list",
        ]
        assert all(len(line) <= 80 for line in lines)
        text = " ".join(result.output.split())
        assert (
            "Writes the proxy config: --config, else the environment (such as "
            "MEMTOMEM_STM_PROXY__CONFIG_PATH), else ~/.memtomem/stm_proxy.json. "
            "mms import --apply writes ~/.mms/registry.toml instead."
        ) in text
        for line in example_lines:
            cmd = shlex.split(line)[1]
            with cli.commands[cmd].make_context(cmd, shlex.split(line)[2:]):
                pass

    def test_cursor_project_import_persists_checkout_cwd(
        self, runner, config, monkeypatch, tmp_path
    ):
        """A global proxy keeps Cursor's implicit project execution context."""
        project = tmp_path / "cursor-project"
        cursor_dir = project / ".cursor"
        cursor_dir.mkdir(parents=True)
        (cursor_dir / "mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(project)
        self._seed_config(config, {})

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]["repo-tool"]
        assert saved["command"] == "./run.sh"
        assert saved["cwd"] == str(project.resolve())

    def test_from_clients_happy_path_imports_new_server(self, runner, config, monkeypatch):
        """Fresh candidate + existing server in config → imports candidate,
        preserves existing entry, and shows the discovery header."""
        self._seed_config(
            config, {"existing": {"prefix": "ex", "command": "old", "transport": "stdio"}}
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@fs"],
                        "compression": "auto",
                        "max_result_chars": 8000,
                    },
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="all\n\n",  # pick all + accept suggested prefix
        )
        assert result.exit_code == 0, result.output
        assert "Found 1 new MCP server" in result.output
        assert "Added 1 server" in result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert set(data["upstream_servers"]) == {"existing", "filesystem"}
        fs = data["upstream_servers"]["filesystem"]
        assert fs["command"] == "npx"
        assert fs["prefix"] == "filesystem"  # default suggestion

    def test_from_clients_fresh_config_writes_strict_cache_policy(
        self, runner, config, monkeypatch
    ):
        """`add --from-clients` with no config file yet creates one — same
        strict template as init/add. An EXISTING config is not retro-migrated
        (covered for the shared _load path by TestAddPersistence)."""
        assert not config.exists()
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem", "X", entry={"transport": "stdio", "command": "npx", "args": []}
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert data["cache"] == {"tool_annotation_policy": "strict"}
        assert "filesystem" in data["upstream_servers"]

    def test_from_clients_import_alias(self, runner, config, monkeypatch):
        """`--import` is a flag synonym for `--from-clients`; must hit the
        same code path without any other difference."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem", "X", entry={"transport": "stdio", "command": "npx", "args": []}
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--import", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "filesystem" in data["upstream_servers"]

    def test_filters_already_registered_by_name(self, runner, config, monkeypatch):
        """Discovered candidate whose name matches an existing server is
        dropped with a skip notice — the user isn't forced to re-review or
        re-pick a prefix for something they've already configured."""
        self._seed_config(
            config,
            {
                "filesystem": {
                    "prefix": "fs",
                    "transport": "stdio",
                    "command": "different",
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand("filesystem", "X", entry={"transport": "stdio", "command": "npx"}),
                _cand(
                    "github",
                    "Y",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@gh"]},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "Skipping: 'filesystem'" in result.output
        assert "already registered" in result.output
        assert "Found 1 new MCP server" in result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        # Existing filesystem entry preserved (different command proves it wasn't overwritten).
        assert data["upstream_servers"]["filesystem"]["command"] == "different"
        assert "github" in data["upstream_servers"]

    def test_filters_already_registered_by_signature(self, runner, config, monkeypatch):
        """Same (command, args) under a different name → still dedup'd so
        users don't end up with two registrations of the same underlying
        server (would double-surface tools)."""
        self._seed_config(
            config,
            {
                "my-fs": {
                    "prefix": "fs",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@fs"],
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem",
                    "X",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@fs"]},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="",  # no prompts expected — exits early
        )
        assert result.exit_code == 0, result.output
        assert "Skipping: 'filesystem'" in result.output
        assert "matches an existing server" in result.output
        assert "All discovered servers are already registered." in result.output

        # Nothing was appended.
        data = json.loads(config.read_text(encoding="utf-8"))
        assert set(data["upstream_servers"]) == {"my-fs"}

    def test_relative_stdio_commands_in_different_cwds_are_not_deduplicated(
        self, runner, config, monkeypatch
    ):
        """Project cwd is part of stdio identity for relative commands.

        Two checkouts can each carry a distinct ``./run.sh`` server. Treating
        only command and args as identity would silently skip the second one.
        """
        self._seed_config(
            config,
            {
                "repo-a-tool": {
                    "prefix": "repo_a",
                    "transport": "stdio",
                    "command": "./run.sh",
                    "cwd": "/repo/a",
                }
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-b-tool",
                    "Cursor (project)",
                    entry={"transport": "stdio", "command": "./run.sh", "cwd": "/repo/b"},
                )
            ],
        )

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert set(data["upstream_servers"]) == {"repo-a-tool", "repo-b-tool"}
        assert data["upstream_servers"]["repo-b-tool"]["cwd"] == "/repo/b"

    def test_a_repo_local_candidate_from_another_checkout_is_not_a_duplicate(
        self, runner, config, monkeypatch
    ):
        """The dedup side of the implied-cwd rule (#955 review 2).

        The registered entry is rooted at another checkout, so this checkout's
        project file describes a different server and must still be offered.
        """
        self._seed_config(
            config,
            {
                "repo-a-tool": {
                    "prefix": "repo_a",
                    "transport": "stdio",
                    "command": "./run.sh",
                    "cwd": "/repo/a",
                }
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-b-tool",
                    ".mcp.json (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                )
            ],
        )

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert [row["name"] for row in payload["imported"]] == ["repo-b-tool"]
        assert payload["skipped"] == []

    def test_a_cwd_only_on_the_registered_side_is_still_a_duplicate(
        self, runner, config, monkeypatch
    ):
        """Dedup reads the same identity rule as prune (#955 review).

        The registered entry records a cwd; the discovered candidate cannot.
        Treating that as a difference would re-import the server the user
        already has under another name.
        """
        self._seed_config(
            config,
            {
                "repo-a-tool": {
                    "prefix": "repo_a",
                    "transport": "stdio",
                    "command": "./run.sh",
                    "cwd": "/repo/a",
                }
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "same-server-other-name",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["imported"] == []
        assert payload["skipped"] == [
            {"name": "same-server-other-name", "reason": "duplicate_signature"}
        ]

    def test_a_different_env_under_another_name_is_imported(self, runner, config, monkeypatch):
        """The import direction of #983, and the direction that gets *more*
        permissive: the same command against a different database is a
        different server, so dedup must stop collapsing the two."""
        self._seed_config(
            config,
            {
                "db-staging": {
                    "prefix": "stg",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": {"DB": "staging"},
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-prod",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@db"],
                        "env": {"DB": "prod"},
                    },
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["skipped"] == []
        assert [row["name"] for row in payload["imported"]] == ["db-prod"]

    def test_the_same_env_under_another_name_is_still_deduped(self, runner, config, monkeypatch):
        """Positive control: identical env keeps the ``duplicate_signature``
        skip, which exists so one server is not proxied and advertised twice."""
        self._seed_config(
            config,
            {
                "db-prod": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": {"DB": "prod"},
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-alias",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@db"],
                        "env": {"DB": "prod"},
                    },
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["skipped"] == [
            {"name": "db-alias", "reason": "duplicate_signature"}
        ]

    def test_a_same_name_env_difference_is_still_already_registered(
        self, runner, config, monkeypatch
    ):
        """The name check runs before identity, so the issue's own shape --
        one name, two envs -- is declined on the name and never reaches the
        comparator. Widening identity must not turn it into an import."""
        self._seed_config(
            config,
            {
                "docs": {
                    "prefix": "docs",
                    "transport": "stdio",
                    "command": "npx",
                    "env": {"DB": "staging"},
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "env": {"DB": "prod"}},
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["imported"] == []
        assert payload["skipped"] == [{"name": "docs", "reason": "already_registered"}]

    def test_an_unreadable_env_block_declines_a_same_command_candidate(
        self, runner, config, monkeypatch
    ):
        """Fail-closed on the non-destructive side too: an entry whose ``env``
        cannot be read may be this candidate's server, so importing a second
        copy is refused with a reason rather than done silently (#955 rule,
        #983 fields)."""
        self._seed_config(
            config,
            {
                "db": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": ["DB=prod"],
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-alias",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@db"]},
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["skipped"] == [
            {"name": "db-alias", "reason": "ambiguous_identity"}
        ]

    def test_an_unreadable_env_declines_a_candidate_that_states_its_own_env(
        self, runner, config, monkeypatch
    ):
        """The decline must not depend on the candidate being silent about
        env. What cannot be read is precisely the field the unreadable entry
        would compare on, so a candidate stating one is exactly as ambiguous
        — comparing the full signature here would let it through (codex)."""
        self._seed_config(
            config,
            {
                "db": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": ["DB=prod"],
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-alias",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@db"],
                        "env": {"DB": "prod"},
                    },
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["skipped"] == [
            {"name": "db-alias", "reason": "ambiguous_identity"}
        ]

    def test_a_broken_origin_still_lets_a_different_env_through(self, runner, config, monkeypatch):
        """The two reasons an entry is unresolved are not the same reason. An
        unreadable ``origin`` leaves only the checkout unknown, and a
        different env already proves these are different servers whatever
        that checkout is — so the decline is scoped to the field that is
        actually unreadable (codex round 2)."""
        self._seed_config(
            config,
            {
                "db": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": {"DB": "staging"},
                    "origin": {"schema_version": 1, "source": {"kind": "not-a-real-kind"}},
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-prod",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@db"],
                        "env": {"DB": "prod"},
                    },
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["skipped"] == []
        assert [row["name"] for row in payload["imported"]] == ["db-prod"]

    def test_a_broken_origin_still_declines_a_matching_env(self, runner, config, monkeypatch):
        """Positive control for the test above: with the env equal, the
        unknown checkout is the only thing left to tell these apart, so the
        candidate is still declined."""
        self._seed_config(
            config,
            {
                "db": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": {"DB": "staging"},
                    "origin": {"schema_version": 1, "source": {"kind": "not-a-real-kind"}},
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db-alias",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "@db"],
                        "env": {"DB": "staging"},
                    },
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["skipped"] == [
            {"name": "db-alias", "reason": "ambiguous_identity"}
        ]

    def test_an_unreadable_entry_still_lets_a_different_command_through(
        self, runner, config, monkeypatch
    ):
        """Positive control: the decline is scoped to the command it cannot
        resolve, not to every candidate in the run."""
        self._seed_config(
            config,
            {
                "db": {
                    "prefix": "db",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@db"],
                    "env": ["DB=prod"],
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "other",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@other"]},
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["skipped"] == []
        assert [row["name"] for row in payload["imported"]] == ["other"]

    def test_an_unreadable_headers_block_declines_a_same_url_candidate(
        self, runner, config, monkeypatch
    ):
        """Headers apply to HTTP, so the readability check runs before the
        transport branch that only stdio identity would reach."""
        self._seed_config(
            config,
            {
                "api": {
                    "prefix": "api",
                    "transport": "streamable_http",
                    "url": "https://x/mcp",
                    "headers": "Authorization: Bearer a",
                },
            },
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "api-alias",
                    "Claude Code (user)",
                    entry={"transport": "streamable_http", "url": "https://x/mcp"},
                )
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["skipped"] == [
            {"name": "api-alias", "reason": "ambiguous_identity"}
        ]

    def test_all_registered_exits_cleanly(self, runner, config, monkeypatch):
        """When every discovered candidate is already registered, we exit
        with a no-op message instead of prompting for an empty selection."""
        self._seed_config(
            config,
            {"filesystem": {"prefix": "fs", "transport": "stdio", "command": "npx"}},
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand("filesystem", "X", entry={"transport": "stdio", "command": "x"}),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output
        assert "All discovered servers are already registered." in result.output

    def test_no_candidates_discovered_exits_cleanly(self, runner, config, monkeypatch):
        """No MCP-client configs on the machine → no-op with a pointer to
        the manual `mms add NAME ...` path."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [])

        result = runner.invoke(cli, ["add", "--from-clients", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "No MCP servers found" in result.output
        assert "mms add <NAME>" in result.output

    def test_rejects_conflicting_name_and_prefix(self, runner, config, monkeypatch):
        """Passing NAME or --prefix alongside --from-clients is a usage
        error — silently ignoring them would be surprising."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [])

        result = runner.invoke(
            cli,
            [
                "add",
                "mysrv",
                "--from-clients",
                "--prefix",
                "fs",
                "--command",
                "x",
                "--header",
                "A=b",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code != 0
        assert "--from-clients cannot be combined with" in result.output
        # Lists the conflicting flags by name so the user knows what to drop.
        assert "NAME" in result.output
        assert "--prefix" in result.output
        assert "--command" in result.output
        assert "--header" in result.output

    def _one_importable_candidate(self):
        return [_cand("echo", "Claude Desktop", raw={"command": "python3", "args": ["-c", "pass"]})]

    def test_import_alone_saves_the_candidate_the_rejection_tests_use(
        self, runner, config, monkeypatch
    ):
        """Control for the rejection tests below: the same invocation without a
        per-server option reaches the import and writes the candidate."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())

        result = runner.invoke(cli, ["add", "--import", "--all", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"echo"}
        assert servers["echo"]["compression"] == "auto"
        assert "max_result_chars" not in servers["echo"]

    @pytest.mark.parametrize(
        ("option", "value"),
        [
            ("--transport", "sse"),
            ("--compression", "truncate"),
            ("--max-chars", "500"),
            # Passing an option's own default is still passing an option the
            # import does not read.
            ("--transport", "stdio"),
            ("--compression", "auto"),
        ],
    )
    def test_rejects_a_per_server_option_the_import_does_not_apply(
        self, runner, config, monkeypatch, option, value
    ):
        """The import writes each entry's transport from its discovered
        definition, ``auto`` compression and no budget, so one of these options
        next to it would be accepted and dropped (#1845)."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(cli, ["add", "--import", "--all", option, value, *_cfg_args(config)])

        assert result.exit_code == 2, result.output
        assert f"--from-clients cannot be combined with: {option}." in result.output
        assert config.read_bytes() == before

    def test_rejection_names_every_conflicting_input_at_once(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(
            cli,
            [
                "add",
                "--import",
                "--all",
                "--max-chars",
                "500",
                "--compression",
                "none",
                "--transport",
                "sse",
                "--prefix",
                "fs",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 2, result.output
        assert (
            "--from-clients cannot be combined with: "
            "--prefix, --transport, --compression, --max-chars."
        ) in result.output
        assert config.read_bytes() == before

    @pytest.mark.parametrize(
        ("label", "argv"),
        [
            ("NAME", ["mysrv"]),
            ("--prefix", ["--prefix", "fs"]),
            ("--command", ["--command", "uvx"]),
            ("--args", ["--args", "mcp-server-fetch"]),
            ("--url", ["--url", "https://host/mcp"]),
            ("--env", ["--env", "A=b"]),
            ("--header", ["--header", "A=b"]),
            # An empty value is still an input the import does not read.
            ("NAME", [""]),
            ("--prefix", ["--prefix", ""]),
            ("--prefix", ["--prefix="]),
            ("--command", ["--command", ""]),
            ("--args", ["--args", ""]),
            ("--url", ["--url", ""]),
            ("--env", ["--env", ""]),
            ("--header", ["--header", ""]),
        ],
    )
    def test_rejects_a_single_server_input_whatever_its_value(
        self, runner, config, monkeypatch, label, argv
    ):
        """The import reads none of the single-server inputs, so the guard asks
        whether one was passed, not what it holds (#1865)."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(cli, ["add", *argv, "--import", "--all", *_cfg_args(config)])

        assert result.exit_code == 2, result.output
        assert f"--from-clients cannot be combined with: {label}." in result.output
        assert config.read_bytes() == before

    def test_rejection_lists_all_ten_inputs_in_one_order(self, runner, config, monkeypatch):
        """The names come out in one fixed order, whatever order they were typed in."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(
            cli,
            [
                "add",
                "--max-chars",
                "500",
                "--header",
                "A=b",
                "--compression",
                "none",
                "--url",
                "https://host/mcp",
                "--env",
                "A=b",
                "--transport",
                "sse",
                "--args",
                "mcp-server-fetch",
                "--command",
                "uvx",
                "--prefix",
                "fs",
                "mysrv",
                "--import",
                "--all",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 2, result.output
        assert (
            "--from-clients cannot be combined with: NAME, --prefix, --command, --args, "
            "--url, --env, --header, --transport, --compression, --max-chars."
        ) in " ".join(result.output.split())
        assert config.read_bytes() == before

    def test_rejects_two_empty_values_together(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(
            cli,
            ["add", "--import", "--all", "--prefix", "", "--command", "", *_cfg_args(config)],
        )

        assert result.exit_code == 2, result.output
        assert "--from-clients cannot be combined with: --prefix, --command." in result.output
        assert config.read_bytes() == before

    def test_rejection_names_an_empty_value_next_to_a_non_empty_one(
        self, runner, config, monkeypatch
    ):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._one_importable_candidate())
        before = config.read_bytes()

        result = runner.invoke(
            cli,
            ["add", "--import", "--all", "--prefix", "", "--command", "x", *_cfg_args(config)],
        )

        assert result.exit_code == 2, result.output
        assert "--from-clients cannot be combined with: --prefix, --command." in result.output
        assert config.read_bytes() == before

    def test_help_lists_every_input_the_import_rejects(self, runner):
        result = runner.invoke(cli, ["add", "--help"])

        assert result.exit_code == 0, result.output
        assert (
            "Incompatible with NAME / --prefix / --command / --args / --url / --env / "
            "--header / --transport / --compression / --max-chars."
        ) in " ".join(result.output.split())

    def test_validate_flag_probes_only_picked_servers(self, runner, config, monkeypatch):
        """With --validate, the selected subset gets probed; unpicked
        candidates must not reach _probe_servers (would be surprising
        perf cost for servers the user declined)."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "X", entry={"transport": "stdio", "command": "ca"}),
                _cand("b", "Y", entry={"transport": "stdio", "command": "cb"}),
            ],
        )

        probe_calls: list[dict] = []

        async def fake_probe_servers(servers, timeout):
            probe_calls.append(dict(servers))
            return {n: _probe_ok(tools=3) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--validate", *_cfg_args(config)],
            input="1\n\n",  # pick only index 1 (server "a")
        )
        assert result.exit_code == 0, result.output
        assert "Reachable:" in result.output
        assert "Validating 1 server" in result.output

        assert len(probe_calls) == 1
        assert set(probe_calls[0].keys()) == {"a"}  # "b" not probed

    def test_candidate_name_escaped_through_the_whole_import(self, runner, config, monkeypatch):
        """The import walks one name past the user four times — preview,
        per-server header, probe result, summary — and the name is a key
        from *another* client's config, which never passed `add`'s
        validation (#755). The header is the load-bearing one: `_hdr`
        wraps it in a bold span, so an ESC inside would end the styling
        this command emitted."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "ev\ril", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}
                ),
            ],
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=3) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        assert "\r" not in result.output
        assert "Configuring 'ev\\u000Dil'" in result.output
        assert "Reachable: ev\\u000Dil" in result.output
        # The name is still stored verbatim — this is a display fix.
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "ev\ril" in data["upstream_servers"]

    def test_prints_source_removal_hint_per_client(self, runner, config, monkeypatch):
        """After a successful import, the user sees a per-source hint for
        removing the direct registration from the originating MCP client.
        Without it, tools are advertised on two paths (direct + STM) and the
        direct path bypasses compression/caching/LTM surfacing — see #202."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-user",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@u"]},
                ),
                _cand(
                    "from-local",
                    "Claude Code (project)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@l"]},
                ),
                _cand(
                    "from-proj",
                    ".mcp.json (project)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@p"]},
                ),
                _cand(
                    "from-desktop",
                    "Claude Desktop",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
                    duplicates=(
                        _cand(
                            "from-desktop",
                            "Claude Code (user)",
                            entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
                        ),
                    ),
                ),
            ],
        )
        result = runner.invoke(
            cli,
            # The set spans every Claude Code scope, and a `.mcp.json` row is
            # repo-local by definition, so the trust gate is acknowledged here
            # rather than the row being dropped — the subject is the hint.
            ["add", "--from-clients", "--allow-project-configs", *_cfg_args(config)],
            input="all\n\n\n\n\n",  # pick all + accept suggested prefix for each
        )
        assert result.exit_code == 0, result.output

        # Per-source remediation, matching `claude mcp remove -s <scope>` flags.
        assert "claude mcp remove from-user -s user" in result.output
        assert "claude mcp remove from-local -s local" in result.output
        assert "claude mcp remove from-proj -s project" in result.output
        # Claude Desktop has no CLI analog — print a file-edit hint instead.
        assert "claude_desktop_config.json" in result.output
        assert "from-desktop" in result.output
        # `duplicate_in` yields a second hint line for the same server.
        assert "claude mcp remove from-desktop -s user" in result.output

    def test_no_removal_hint_when_nothing_imported(self, runner, config, monkeypatch):
        """Empty selection → no "Added" block, no removal hint either. The
        warning is scoped to actually-imported servers."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "skipme", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="\n",  # empty selection = decline
        )
        assert result.exit_code == 0, result.output
        assert "No servers selected" in result.output
        assert "claude mcp remove" not in result.output

    def test_removal_hint_shell_quotes_discovered_name(self):
        """`name` is a server name read from *another client's* config — input
        this repo does not validate. A name with whitespace must stay one argv
        token in the pasted `claude mcp remove` command (#741)."""
        from memtomem_stm.cli.proxy import _source_removal_hint

        hint = _source_removal_hint("my server", "Claude Code (user)")
        assert shlex.split(hint) == ["claude", "mcp", "remove", "my server", "-s", "user"]

    def test_removal_hint_uses_cmd_quoting_on_windows(self, monkeypatch):
        """POSIX `shlex.quote` single-quotes are literal in `cmd.exe`; `_shell_join`
        must render the whitespace name with `cmd.exe`-valid double quotes on
        win32 (#745). Monkeypatched platform runs the branch on POSIX runners too."""
        from memtomem_stm.cli.proxy import _source_removal_hint

        monkeypatch.setattr(sys, "platform", "win32")
        hint = _source_removal_hint("my server", "Claude Code (user)")
        assert hint == 'claude mcp remove "my server" -s user'

    def test_removal_hint_unknown_source_escapes_both_values(self):
        """The unrecognized-label branch renders ``# Remove '<name>' from
        <source>.`` as prose rather than a command, so ``_shell_join`` never
        sees it. Both interpolations are untrusted here — reaching this branch
        means ``source`` itself was not one of the known labels (#754)."""
        from memtomem_stm.cli.proxy import _source_removal_hint

        hint = _source_removal_hint("bad\x1bname", "weird\rsource")
        assert hint == "# Remove 'bad\\u001Bname' from weird\\u000Dsource."

    def test_removal_hint_desktop_branch_escapes_name(self):
        """The Claude Desktop branch is prose too (STM never edits that config
        itself). The path comes from ``_desktop_config_path()`` — platform
        state, not config — so only the name is escaped."""
        from memtomem_stm.cli.proxy import _desktop_config_path, _source_removal_hint

        hint = _source_removal_hint("bad\nname", "Claude Desktop")
        assert hint == (
            f"# Edit {_desktop_config_path()} and remove 'bad\\u000Aname' under mcpServers."
        )


class TestServerIdentity:
    """Stdio ``cwd`` joins identity, but only where both sides record one.

    ``_normalize_client_entry`` emits no ``cwd``, so a host row and every
    candidate built from one carry none. Folding ``cwd`` into
    ``_server_signature`` unconditionally therefore made a cwd-bearing STM
    entry a stranger to its own host registration (#955 review).
    """

    @staticmethod
    def _stdio(**extra):
        return {"transport": "stdio", "command": "./run.sh", **extra}

    def test_two_recorded_cwds_that_differ_are_two_servers(self):
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(cwd="/repo/a"), self._stdio(cwd="/repo/b")) is False

    def test_two_recorded_cwds_that_match_are_one_server(self):
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(cwd="/repo/a"), self._stdio(cwd="/repo/a")) is True

    def test_a_cwd_on_one_side_only_still_matches(self):
        """The host side cannot express a cwd, so its absence is not a
        difference — this is the pair every prune and dedup hit."""
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(cwd="/repo/a"), self._stdio()) is True
        assert _same_server(self._stdio(), self._stdio(cwd="/repo/a")) is True

    def test_a_different_command_is_not_the_same_server(self):
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(), self._stdio(command="other")) is False

    def test_no_signature_on_either_side_is_undecided(self):
        """``None`` is not ``False``: the caller falls back to a name match."""
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server({"transport": "stdio"}, self._stdio()) is None
        assert _same_server(self._stdio(), {"transport": "stdio"}) is None

    def test_cwd_is_ignored_for_http_transports(self):
        from memtomem_stm.cli.proxy import _same_server

        a = {"transport": "streamable_http", "url": "https://x/mcp", "cwd": "/repo/a"}
        b = {"transport": "streamable_http", "url": "https://x/mcp", "cwd": "/repo/b"}
        assert _same_server(a, b) is True

    def test_the_signature_itself_carries_no_cwd(self):
        """It is used as a set/equality key elsewhere; cwd belongs to the
        comparator, which can treat a missing value as "unknown"."""
        from memtomem_stm.cli.proxy import _server_signature

        assert _server_signature(self._stdio(cwd="/repo/a")) == _server_signature(self._stdio())

    # ── env / headers (#983) ──

    @staticmethod
    def _http(**extra):
        return {"transport": "streamable_http", "url": "https://x/mcp", **extra}

    def test_the_same_command_with_a_different_env_is_a_different_server(self):
        """The whole of #983: one command line against two databases is two
        servers, and prune deleted the host entry holding the only copy of
        the other one's configuration."""
        from memtomem_stm.cli.proxy import _same_server

        assert (
            _same_server(self._stdio(env={"DB": "prod"}), self._stdio(env={"DB": "stg"})) is False
        )

    def test_an_absent_env_equals_an_empty_one(self):
        """Absent, ``None`` and ``{}`` are one state: the normalizer drops an
        empty dict, so an imported entry must still match its host row."""
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(), self._stdio(env={})) is True
        assert _same_server(self._stdio(env=None), self._stdio()) is True
        assert _same_server(self._stdio(env={}), self._stdio(env=None)) is True
        # Positive control: the same pair with a value present is not a match.
        assert _same_server(self._stdio(), self._stdio(env={"DB": "prod"})) is False

    def test_a_dangerous_env_key_is_outside_identity(self):
        """Import filters ``_DANGEROUS_ENV_KEYS`` out, so comparing them would
        make every imported entry a stranger to the row it came from. The
        verbatim value still lives in ``origin.original`` and the prune backup
        log, and eject deep-equals the raw entry before releasing anything."""
        from memtomem_stm.cli.proxy import _same_server

        host = self._stdio(env={"DB": "prod", "LD_PRELOAD": "/tmp/a.so"})
        stm = self._stdio(env={"DB": "prod"})
        assert _same_server(host, stm) is True
        assert (
            _same_server(host, self._stdio(env={"DB": "prod", "LD_PRELOAD": "/tmp/b.so"})) is True
        )
        # Positive control: a non-filtered key at the same position does split.
        assert _same_server(host, self._stdio(env={"DB": "prod", "EXTRA": "1"})) is False

    def test_env_values_are_compared_as_strings(self):
        """Host JSON carries ``8080``; the config carries ``"8080"``. One
        setting, so one server — the normalizer str-coerces both sides.

        Green against the pre-#983 code, which read no env at all; verified
        red against the rejected variant that keeps values uncoerced."""
        from memtomem_stm.cli.proxy import _same_server

        assert (
            _same_server(self._stdio(env={"PORT": 8080}), self._stdio(env={"PORT": "8080"})) is True
        )

    def test_env_keys_stay_case_sensitive(self):
        """Environment names are compared case-sensitively — unlike header
        names, and unlike the dangerous-key test, which folds case as import
        does. That is a deliberate choice rather than a platform reading:
        Windows resolves env names case-insensitively, but a config is
        portable and identity must not depend on the machine reading it, so
        `DB` and `db` are two settings everywhere. The cost is confined to
        Windows and to the safe direction — a prune declines, an import
        adopts a second entry — since nothing here is deleted on a mismatch."""
        from memtomem_stm.cli.proxy import _same_server

        assert (
            _same_server(self._stdio(env={"db": "prod"}), self._stdio(env={"DB": "prod"})) is False
        )
        assert _same_server(self._stdio(env={"ld_preload": "x"}), self._stdio()) is True

    def test_the_same_url_with_different_headers_is_a_different_server(self):
        from memtomem_stm.cli.proxy import _same_server

        a = self._http(headers={"Authorization": "Bearer a"})
        b = self._http(headers={"Authorization": "Bearer b"})
        assert _same_server(a, b) is False
        assert _same_server(a, self._http()) is False
        assert _same_server(self._http(), self._http(headers={})) is True

    def test_header_names_fold_case_but_values_do_not(self):
        """Header names are case-insensitive (RFC 9110); values are not."""
        from memtomem_stm.cli.proxy import _same_server

        assert (
            _same_server(
                self._http(headers={"Authorization": "Bearer a"}),
                self._http(headers={"authorization": "Bearer a"}),
            )
            is True
        )
        assert (
            _same_server(
                self._http(headers={"Authorization": "Bearer a"}),
                self._http(headers={"Authorization": "bearer a"}),
            )
            is False
        )

    def test_env_is_not_folded_into_the_headers_slot(self):
        """An stdio ``headers`` and an HTTP ``env`` are inert: each transport
        reads the field that applies to it, so a stray one cannot split a
        pair that is otherwise the same server.

        Green against the pre-#983 code; verified red against the rejected
        variant that folds both fields into both transports."""
        from memtomem_stm.cli.proxy import _same_server

        assert _same_server(self._stdio(headers={"X": "1"}), self._stdio()) is True
        assert _same_server(self._http(env={"DB": "prod"}), self._http()) is True

    def test_the_signature_itself_separates_env(self):
        """The import side compares these tuples directly rather than going
        through ``_same_server`` — an entry whose origin cannot be read is
        held as its signature — so the split has to live in the tuple, not
        only in the comparator."""
        from memtomem_stm.cli.proxy import _server_signature

        assert _server_signature(self._stdio(env={"DB": "prod"})) != _server_signature(
            self._stdio(env={"DB": "stg"})
        )
        assert _server_signature(self._stdio(env={})) == _server_signature(self._stdio())

    def test_args_and_env_occupy_distinct_slots(self):
        """Flat concatenation let an arg spell an env pair. Both are their
        own slot in a fixed-arity tuple.

        Green against the pre-#983 code, which had no env slot to collide
        with; verified red against the rejected flat-concatenation variant."""
        from memtomem_stm.cli.proxy import _same_server

        assert (
            _same_server(
                self._stdio(command="npx", args=["DB", "prod"]),
                self._stdio(command="npx", env={"DB": "prod"}),
            )
            is False
        )


class TestCheckoutScopedIdentity:
    """The checkout a source launches from is part of stdio identity (#955 r2).

    Built on real ``_discover_candidates`` output rather than hand-written
    candidate dicts: the synthetic shape is what let ``Claude Code (project)``
    — checkout-scoped but deliberately not ``is_repo_local``, since its file
    lives in ``$HOME`` — sit outside every checkout comparison while the docs
    said it was inside.
    """

    def _setup_home(self, tmp_path: Path, monkeypatch):
        home = tmp_path / "home"
        home.mkdir()
        set_home(monkeypatch, home)
        desktop = home / "Library/Application Support/Claude"
        desktop.mkdir(parents=True)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod,
            "_desktop_config_path",
            lambda: desktop / "claude_desktop_config.json",
        )
        return home, desktop

    @staticmethod
    def _write_source(kind: str, home: Path, checkout: Path) -> None:
        """Put one stdio server named ``repo-tool`` in ``kind``'s config."""
        entry = {"mcpServers": {"repo-tool": {"command": "./run.sh"}}}
        if kind == "mcp-json":
            (checkout / ".mcp.json").write_text(json.dumps(entry), encoding="utf-8")
        elif kind == "cursor-project":
            (checkout / ".cursor").mkdir(exist_ok=True)
            (checkout / ".cursor" / "mcp.json").write_text(json.dumps(entry), encoding="utf-8")
        elif kind == "claude-project":
            (home / ".claude.json").write_text(
                json.dumps({"projects": {claude_key(checkout): entry}}),
                encoding="utf-8",
            )
        else:  # pragma: no cover - guards a typo in the parametrization
            raise AssertionError(f"unknown checkout-scoped kind: {kind}")

    @pytest.mark.parametrize("kind", ["mcp-json", "claude-project", "cursor-project"])
    def test_every_checkout_scoped_source_states_its_checkout(self, kind, tmp_path, monkeypatch):
        """Discovery-backed: the identity view carries the checkout, whichever
        way that source anchors its recorded path."""
        from memtomem_stm.cli.proxy import _candidate_identity_entry, _discover_candidates

        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        checkout = tmp_path / "repo"
        (checkout / ".git").mkdir(parents=True)  # keys its own project entry (#1271)
        self._write_source(kind, home, checkout)

        cands = _discover_candidates(checkout)
        assert [c.name for c in cands] == ["repo-tool"]
        identity = _candidate_identity_entry(cands[0], checkout)
        assert identity["cwd"] == str(checkout.resolve())

    @pytest.mark.parametrize("kind", ["claude-user", "claude-desktop"])
    def test_a_checkout_less_source_states_nothing(self, kind, tmp_path, monkeypatch):
        """Positive control in the other direction: these really do run from
        wherever the client starts, so their absent cwd must stay unknown."""
        from memtomem_stm.cli.proxy import _candidate_identity_entry, _discover_candidates

        home, desktop = self._setup_home(tmp_path, monkeypatch)
        checkout = tmp_path / "repo"
        checkout.mkdir()
        entry = {"mcpServers": {"repo-tool": {"command": "./run.sh"}}}
        target = (
            home / ".claude.json"
            if kind == "claude-user"
            else desktop / "claude_desktop_config.json"
        )
        target.write_text(json.dumps(entry), encoding="utf-8")

        cands = _discover_candidates(checkout)
        assert [c.name for c in cands] == ["repo-tool"]
        assert "cwd" not in _candidate_identity_entry(cands[0], checkout)

    @pytest.mark.parametrize("kind", ["mcp-json", "claude-project", "cursor-project"])
    def test_an_origin_supplies_the_checkout_of_a_registered_entry(self, kind, tmp_path):
        """The STM side of the same rule. An import from one of these sources
        persists no cwd (only Cursor-project does), so without provenance the
        registered entry would match any checkout's row."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        checkout = tmp_path / "repo"
        paths = {
            "mcp-json": checkout / ".mcp.json",
            "claude-project": checkout,
            "cursor-project": checkout / ".cursor" / "mcp.json",
        }
        cfg = {
            "prefix": "repo",
            "transport": "stdio",
            "command": "./run.sh",
            "origin": {"source": {"kind": kind, "path": str(paths[kind])}},
        }

        assert _stm_identity_entry(cfg)["cwd"] == str(checkout)

    def test_an_entry_without_an_origin_keeps_the_wildcard(self):
        """Manual ``mms add`` and pre-provenance imports have no checkout to
        state — documented behavior, not an oversight."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {"prefix": "repo", "transport": "stdio", "command": "./run.sh"}
        assert "cwd" not in _stm_identity_entry(cfg)

    @pytest.mark.parametrize(
        ("source", "why"),
        [
            ({"kind": "mcp-json"}, "checkout-scoped kind with no path"),
            ({"kind": "mcp-json", "path": "repo/.mcp.json"}, "relative path"),
            ({"kind": "mcp-json", "path": "/repo/other.json"}, "wrong anchor for the kind"),
            ({"kind": "cursor-project", "path": "/repo/mcp.json"}, "missing the .cursor segment"),
            ({"kind": "windsurf-project", "path": "/repo/x.json"}, "kind this build cannot read"),
        ],
    )
    def test_an_unresolvable_origin_is_incomparable_not_a_wildcard(self, source, why):
        """A broken claim must not be spent as "runs anywhere" (#955 r3).

        ``origin.source`` is user-editable and ``OriginSource.kind`` is an open
        string by design, so these records exist. Reading one as a wildcard let
        a prune in another checkout delete that checkout's row.
        """
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {
            "transport": "stdio",
            "command": "./run.sh",
            "origin": {"source": source},
        }
        assert _stm_identity_entry(cfg) is None, why

    @pytest.mark.parametrize(
        "origin",
        [
            {},
            {"source": None},
            {"source": "mcp-json"},
            {"duplicates": []},
        ],
        ids=["empty", "null-source", "source-not-an-object", "no-source-key"],
    )
    def test_a_malformed_origin_block_is_a_claim_too(self, origin):
        """Present-but-unreadable is refused; only *absent* is a wildcard.

        The CLI reads these configs without pydantic validation, so a block the
        server would reject still reaches the comparison — and reading it as
        "runs anywhere" is the same data-loss class as an unresolvable path
        (#955 review 4).
        """
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {"transport": "stdio", "command": "./run.sh", "origin": origin}
        assert _stm_identity_entry(cfg) is None

    @pytest.mark.parametrize("origin", ["mcp-json", ["mcp-json"], 7])
    def test_an_origin_that_is_not_an_object_is_refused(self, origin):
        """The block need not be a dict to be present, and a scalar there is
        as unreadable as an empty one."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {"transport": "stdio", "command": "./run.sh", "origin": origin}
        assert _stm_identity_entry(cfg) is None

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    def test_the_candidate_helper_also_skips_http(self, transport):
        """Mirror of the registered-side guard: a checkout on an HTTP
        candidate would be dead weight ``_same_server`` never reads."""
        from memtomem_stm.cli.proxy import _candidate_identity_entry

        cand = _cand(
            "http-tool",
            ".mcp.json (project)",
            entry={"transport": transport, "url": "https://example.test/mcp"},
        )
        assert "cwd" not in _candidate_identity_entry(cand, Path("/repo"))

    def test_the_list_origin_cell_separates_missing_from_unreadable(self):
        """``mms list`` must not render the two states identically (#955 r5).

        The identity guard treats them differently — one keeps the wildcard,
        the other is refused by prune — so the table is where an operator can
        see which one their entry is in.
        """
        from memtomem_stm.cli.proxy import _origin_cell

        assert _origin_cell({"command": "x"}) == "-"
        assert _origin_cell({"command": "x", "origin": None}) == "-"
        assert _origin_cell({"command": "x", "origin": {}}) == "invalid"
        assert _origin_cell({"command": "x", "origin": {"source": {}}}) == "invalid"
        assert (
            _origin_cell({"command": "x", "origin": {"source": {"kind": "mcp-json"}}}) == "mcp-json"
        )

    def test_a_fully_declined_run_does_not_claim_the_servers_are_registered(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The summary follows the skip reasons. Saying "already registered"
        after declining every candidate contradicts the remediation printed a
        line earlier (#955 review 5)."""
        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool-alias": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "origin": {"source": {"kind": "mcp-json"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--allow-project-configs", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert "already registered" not in result.output
        assert "No discovered servers were imported" in result.output

    def test_an_all_registered_run_keeps_its_wording(self, runner, config, tmp_path, monkeypatch):
        """Positive control: the original message must survive for the case it
        was written for — including ``duplicate_signature``, which also means
        the server is registered here, just under another name."""
        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._write_source("mcp-json", home, repo)
        monkeypatch.chdir(repo)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--allow-project-configs", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert "All discovered servers are already registered" in result.output

    @pytest.mark.parametrize("origin", [None, "absent"])
    def test_no_origin_at_all_is_not_a_claim(self, origin):
        """Positive control for the line above: the wildcard must survive for
        a manual ``mms add`` and a pre-provenance import."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg: dict = {"transport": "stdio", "command": "./run.sh"}
        if origin is not None:
            cfg["origin"] = None
        identity = _stm_identity_entry(cfg)
        assert identity is not None and "cwd" not in identity

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    def test_an_http_entry_has_no_checkout_to_lose(self, transport):
        """``_same_server`` ignores cwd for HTTP, so a broken origin there must
        not make an exact URL match incomparable — that would block a prune and
        force a duplicate import for no reason (#955 review 4)."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {
            "transport": transport,
            "url": "https://example.test/mcp",
            "origin": {"source": {"kind": "mcp-json"}},
        }
        identity = _stm_identity_entry(cfg)
        assert identity is not None and "cwd" not in identity

    def test_prune_refuses_an_entry_with_a_malformed_origin(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The destructive caller, on the malformed-block shape."""
        from memtomem_stm.cli import proxy as proxy_mod

        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo_b = tmp_path / "repo-b"
        repo_b.mkdir()

        removals: list[list[str]] = []

        def fake_run(cmd, timeout=5, cwd=None):
            removals.append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        self._write_source("mcp-json", home, repo_b)
        monkeypatch.chdir(repo_b)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "origin": {},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert removals == []

    def test_an_unresolved_entry_declines_a_matching_candidate(
        self, runner, config, tmp_path, monkeypatch
    ):
        """Dedup must not fail OPEN on the incomparable state.

        Dropping the entry from the comparison let a genuine alias import
        again, and two upstreams pointing at one server means the proxy runs
        and advertises it twice. Declining with a reason is the visible,
        actionable outcome (#955 review 4).
        """
        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        self._write_source("mcp-json", home, repo)
        (repo / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool-alias": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "origin": {"source": {"kind": "mcp-json"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["imported"] == []
        assert payload["skipped"] == [{"name": "repo-tool-alias", "reason": "ambiguous_identity"}]
        saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(saved) == {"repo-tool"}

    def test_an_unresolved_entry_does_not_block_a_different_command(
        self, runner, config, tmp_path, monkeypatch
    ):
        """Positive control: the decline is keyed on the base signature, so an
        unrelated server is still importable."""
        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"other-tool": {"command": "./other.sh"}}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "origin": {"source": {"kind": "mcp-json"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert [row["name"] for row in payload["imported"]] == ["other-tool"]
        assert payload["skipped"] == []

    def test_a_checkout_less_origin_is_still_a_wildcard(self):
        """Positive control: the tri-state must not collapse into "refuse
        whenever there is an origin". A user-scope import really does run
        wherever the client starts."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {
            "transport": "stdio",
            "command": "./run.sh",
            "origin": {"source": {"kind": "claude-user"}},
        }
        identity = _stm_identity_entry(cfg)
        assert identity is not None and "cwd" not in identity

    def test_prune_refuses_an_entry_with_an_unresolvable_origin(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The destructive caller fails closed on the incomparable state."""
        from memtomem_stm.cli import proxy as proxy_mod

        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo_b = tmp_path / "repo-b"
        repo_b.mkdir()

        removals: list[list[str]] = []

        def fake_run(cmd, timeout=5, cwd=None):
            removals.append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        self._write_source("mcp-json", home, repo_b)
        monkeypatch.chdir(repo_b)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            # Names a checkout, but the anchor is unreadable —
                            # so which checkout is unknown.
                            "origin": {"source": {"kind": "mcp-json"}},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert removals == []

    def test_add_dedup_uses_the_registered_entry_origin(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The dedup caller reads the STM-side checkout too (#955 r3).

        An import from repo A's ``.mcp.json`` persists no ``cwd`` — only a
        Cursor-project import does — so without reading its origin, an alias in
        repo A would not be recognized as the same server and a genuinely
        different server in repo B would be swallowed as a duplicate. Both
        directions are asserted here; covering only prune left this caller free
        to regress.
        """
        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        self._write_source("mcp-json", home, repo_a)
        monkeypatch.chdir(repo_a)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        first = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--allow-project-configs", *_cfg_args(config)],
        )
        assert first.exit_code == 0, first.output
        saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]["repo-tool"]
        assert "cwd" not in saved, "an .mcp.json import must not persist a cwd"

        # Same checkout, second name: the same server, so it is skipped.
        (repo_a / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool-alias": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        alias = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert alias.exit_code == 0, alias.output
        assert json.loads(alias.stdout)["skipped"] == [
            {"name": "repo-tool-alias", "reason": "duplicate_signature"}
        ]

        # Other checkout, same relative command: a different server, imported.
        self._write_source("mcp-json", home, repo_b)
        (repo_b / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"repo-tool-b": {"command": "./run.sh"}}}),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo_b)
        other = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )
        assert other.exit_code == 0, other.output
        payload = json.loads(other.stdout)
        assert [row["name"] for row in payload["imported"]] == ["repo-tool-b"]
        assert payload["skipped"] == []

    @pytest.mark.parametrize("kind", ["mcp-json", "claude-project", "cursor-project"])
    def test_import_in_one_checkout_then_prune_in_another(
        self, kind, runner, config, tmp_path, monkeypatch
    ):
        """The round trip the unit pieces exist for.

        Import ``repo-tool`` from repo A, walk into repo B which has its own
        unrelated ``repo-tool`` running the same relative command, and prune.
        Repo B's registration must survive: it is a different server.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo_a = tmp_path / "repo-a"
        repo_b = tmp_path / "repo-b"
        # Each keys its own project entry wherever tmp lives (#1271).
        (repo_a / ".git").mkdir(parents=True)
        (repo_b / ".git").mkdir(parents=True)

        removals: list[list[str]] = []

        def fake_run(cmd, timeout=5, cwd=None):
            removals.append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)

        self._write_source(kind, home, repo_a)
        monkeypatch.chdir(repo_a)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        imported = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                *_cfg_args(config),
            ],
        )
        assert imported.exit_code == 0, imported.output
        saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert "repo-tool" in saved

        self._write_source(kind, home, repo_b)
        monkeypatch.chdir(repo_b)
        pruned = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert pruned.exit_code == 0, pruned.output
        assert "No dual-registered upstreams found" in pruned.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in removals)

    def test_the_same_checkout_still_prunes(self, runner, config, tmp_path, monkeypatch):
        """Positive control for the round trip: standing in the checkout the
        entry came from, prune must still fire."""
        from memtomem_stm.cli import proxy as proxy_mod

        home, _desktop = self._setup_home(tmp_path, monkeypatch)
        repo = tmp_path / "repo"
        repo.mkdir()

        removals: list[list[str]] = []

        def fake_run(cmd, timeout=5, cwd=None):
            removals.append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)

        self._write_source("mcp-json", home, repo)
        monkeypatch.chdir(repo)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        imported = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--allow-project-configs", *_cfg_args(config)],
        )
        assert imported.exit_code == 0, imported.output

        pruned = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert pruned.exit_code == 0, pruned.output
        assert removals == [["claude", "mcp", "remove", "repo-tool", "-s", "project"]]

    def test_an_explicit_cwd_wins_over_provenance(self):
        """Provenance is the fallback, never an override: a hand-set cwd is
        what the proxy will actually spawn with."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        cfg = {
            "transport": "stdio",
            "command": "./run.sh",
            "cwd": "/elsewhere",
            "origin": {"source": {"kind": "mcp-json", "path": "/repo/.mcp.json"}},
        }
        assert _stm_identity_entry(cfg)["cwd"] == "/elsewhere"


class TestUnmanagedSources:
    """Cursor is discovered but never written (#955).

    The removal hint and the prune writer both dispatch on
    ``claude_scope is None``, which used to mean exactly one thing: Claude
    Desktop, edited directly. Adding a second such source without a guard
    would have pointed the operator at Desktop's file and deleted the entry
    from it.
    """

    @pytest.mark.parametrize(
        ("label", "expected_file"),
        [
            ("Cursor (user)", "~/.cursor/mcp.json"),
            ("Cursor (project)", ".cursor/mcp.json in this checkout"),
        ],
    )
    def test_removal_hint_names_the_file_not_the_desktop_config(self, label, expected_file):
        """The hint is the whole remediation for a source nothing here writes."""
        from memtomem_stm.cli.proxy import _desktop_config_path, _source_removal_hint

        hint = _source_removal_hint("cursor-tool", label)
        assert expected_file in hint
        assert str(_desktop_config_path()) not in hint

    @pytest.mark.parametrize("label", ["Cursor (user)", "Cursor (project)"])
    def test_prune_refuses_rather_than_editing_the_desktop_config(
        self, label, tmp_path, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(
            json.dumps({"mcpServers": {"cursor-tool": {"command": "node"}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)
        before = desktop.read_bytes()

        ok, err = proxy_mod._prune_from_source("cursor-tool", label, {"command": "node"})

        assert ok is False
        assert err is not None and "by hand" in err
        assert desktop.read_bytes() == before

    def test_the_desktop_writer_still_works(self, tmp_path, monkeypatch):
        """Positive control: the guard must not disarm the one real writer."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(
            json.dumps({"mcpServers": {"cursor-tool": {"command": "node"}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)

        ok, err = proxy_mod._prune_from_source(
            "cursor-tool", "Claude Desktop", {"command": "node"}
        )

        assert (ok, err) == (True, None)
        assert json.loads(desktop.read_text(encoding="utf-8"))["mcpServers"] == {}

    @pytest.mark.parametrize(
        "now",
        [
            {"command": "/bin/other", "timeout": 99},
            {"command": "node", "disabled": True},
            {"command": "node"},
            "node",
            None,
        ],
    )
    def test_the_desktop_writer_leaves_an_entry_that_changed(self, tmp_path, monkeypatch, now):
        """The entry was backed up as read, and one edited since, for example
        while the prompt was open, was deleted in its place (#1900)."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(json.dumps({"mcpServers": {"cursor-tool": now}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)
        before = desktop.read_bytes()

        ok, err = proxy_mod._prune_from_source(
            "cursor-tool", "Claude Desktop", {"command": "node", "disabled": 1}
        )

        assert (ok, err) == (
            False,
            f"'cursor-tool' in {desktop} changed after STM read it, so it was left in place; "
            "the backup holds the entry as first read, so keep a copy of this one "
            "if you remove it by hand",
        )
        assert desktop.read_bytes() == before

    def test_the_desktop_writer_refuses_an_entry_too_deep_to_compare(self, tmp_path, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(
            json.dumps({"mcpServers": {"cursor-tool": {"command": "node"}}}), encoding="utf-8"
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)
        before = desktop.read_bytes()

        def too_deep(_left, _right):
            raise RecursionError("private-canary")

        monkeypatch.setattr(proxy_mod, "json_equal", too_deep)

        result = proxy_mod._prune_from_source("cursor-tool", "Claude Desktop", {"command": "node"})

        assert result == (
            False,
            f"'cursor-tool' in {desktop} is nested too deeply to compare, so it was left in "
            "place; keep a copy of it if you remove it by hand",
        )
        assert desktop.read_bytes() == before

    def test_the_desktop_writer_removes_an_entry_written_another_way(self, tmp_path, monkeypatch):
        """Positive control for the comparison: key order and ``1`` for
        ``1.0`` are the same JSON value."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(
            '{"mcpServers": {"cursor-tool": {"timeout": 1, "command": "node"}}}', encoding="utf-8"
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)

        ok, err = proxy_mod._prune_from_source(
            "cursor-tool", "Claude Desktop", {"command": "node", "timeout": 1.0}
        )

        assert (ok, err) == (True, None)
        assert json.loads(desktop.read_text(encoding="utf-8"))["mcpServers"] == {}

    @pytest.mark.parametrize("kind", ["cursor-user", "cursor-project"])
    def test_eject_refuses_an_unmanaged_target(self, kind):
        import click

        from memtomem_stm.cli.proxy import _parse_eject_to

        with pytest.raises(click.UsageError) as excinfo:
            _parse_eject_to(kind)
        message = str(excinfo.value)
        assert kind not in message.split("(got")[0]
        assert "claude-user" in message

    @staticmethod
    def _cursor_candidate():
        return _cand("cursor-tool", "Cursor (user)", raw={"command": "node"})

    def test_the_default_plan_never_reaches_an_unmanaged_source(self, tmp_path, monkeypatch):
        """Import-time prune classifies a Cursor row the way standalone does.

        With no explicit allowlist the writable half of ``_prune_targets`` is
        the plan, so the row is neither attempted nor reported as a failure —
        the standalone command has always called it manual, and one row must
        not be an error on one surface and a normal outcome on the other
        (#955 review).
        """
        from memtomem_stm.cli import proxy as proxy_mod

        backup = tmp_path / "pruned_upstreams.json"
        monkeypatch.setattr(proxy_mod, "_pruned_backup_path", lambda: backup)

        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("manual-only source reached the prune writer")

        monkeypatch.setattr(proxy_mod, "_prune_from_source", fail_if_called)

        pruned, failed = proxy_mod._prune_imported_candidates(
            [self._cursor_candidate()],
            pruned_at="2026-09-03T00:00:00Z",
            proxy_config=tmp_path / "stm_proxy.json",
        )

        assert (pruned, failed) == ([], [])
        assert not backup.exists()

    def test_prune_writes_no_backup_row_for_a_refused_source(self, tmp_path, monkeypatch):
        """The refusal comes before the append, not after (#955).

        The backup log is append-only and its newest row for a name is what
        eject's retry hint reads. A row written for a prune that then refuses
        would shadow an older real backup and name a ``--to`` target eject
        does not accept.

        Reached by naming the unmanaged row in ``allowed_sources`` explicitly,
        which is what a caller that computed its own plan wrongly would do.
        The refusal is rendered here rather than fetched from the writer, so
        the writer must not be called at all.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        backup = tmp_path / "pruned_upstreams.json"
        monkeypatch.setattr(proxy_mod, "_pruned_backup_path", lambda: backup)

        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("manual-only source reached the prune writer")

        monkeypatch.setattr(proxy_mod, "_prune_from_source", fail_if_called)

        pruned, failed = proxy_mod._prune_imported_candidates(
            [self._cursor_candidate()],
            pruned_at="2026-09-03T00:00:00Z",
            proxy_config=tmp_path / "stm_proxy.json",
            allowed_sources={("cursor-tool", "Cursor (user)")},
        )

        assert pruned == []
        assert [(n, src) for n, src, _ in failed] == [("cursor-tool", "Cursor (user)")]
        assert "by hand" in failed[0][2]
        assert not backup.exists()

    def test_the_writer_refuses_an_unmanaged_spec_before_its_scope(self, monkeypatch):
        """The two readers of ``managed`` agree on precedence (#955 review).

        ``_prune_imported_candidates`` checks ``managed`` first. A spec that is
        unmanaged *and* carries a ``claude_scope`` would, under the opposite
        order inside the writer, delete the host entry while the caller
        reported the row as untouched.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        spec = proxy_mod._SourceSpec("Ghost", "ghost", "user", managed=False)
        monkeypatch.setitem(proxy_mod._SOURCE_BY_LABEL, "Ghost", spec)

        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("an unmanaged source shelled out to `claude mcp remove`")

        monkeypatch.setattr(proxy_mod, "_claude_mcp_remove", fail_if_called)

        ok, err = proxy_mod._prune_from_source("ghost-tool", "Ghost", {"command": "x"})

        assert ok is False
        assert err is not None and "by hand" in err

    def test_prune_still_backs_up_a_managed_source(self, tmp_path, monkeypatch):
        """Positive control: the early refusal must not skip the real backup."""
        from memtomem_stm.cli import proxy as proxy_mod

        backup = tmp_path / "pruned_upstreams.json"
        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(
            json.dumps({"mcpServers": {"desk-tool": {"command": "node"}}}), encoding="utf-8"
        )
        monkeypatch.setattr(proxy_mod, "_pruned_backup_path", lambda: backup)
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)
        cand = _cand(
            "desk-tool",
            "Claude Desktop",
            raw={"command": "node"},
            source_ref={"kind": "claude-desktop"},
        )

        pruned, failed = proxy_mod._prune_imported_candidates(
            [cand], pruned_at="2026-09-03T00:00:00Z", proxy_config=tmp_path / "stm_proxy.json"
        )

        assert failed == []
        assert pruned == [("desk-tool", "Claude Desktop")]
        assert backup.exists()

    def test_the_eject_writer_refuses_rather_than_writing_the_desktop_file(
        self, tmp_path, monkeypatch
    ):
        """Backstop under the resolver, at the site that had the fallthrough.

        ``_eject_host_write``'s final branch writes Claude Desktop's config for
        every kind it does not name. Plan resolution refuses `cursor-*` before
        it, but a rule with two readers goes wrong one copy at a time, and this
        copy is the one holding the file handle.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        desktop = tmp_path / "claude_desktop_config.json"
        desktop.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop)
        before = desktop.read_bytes()
        plan = proxy_mod._EjectPlan(
            name="cursor-tool",
            kind="cursor-user",
            path=None,
            payload={"command": "node"},
        )

        ok, err = proxy_mod._eject_host_write(plan)

        assert ok is False
        assert err is not None and "cannot be ejected" in err
        assert desktop.read_bytes() == before

    @pytest.mark.parametrize(
        ("kind", "expected_file"),
        [
            ("cursor-user", "~/.cursor/mcp.json"),
            ("cursor-project", ".cursor/mcp.json in this checkout"),
        ],
    )
    def test_the_manual_eject_hint_names_the_cursor_file(self, kind, expected_file):
        """The failure-reporting path had the same fallthrough as the writer.

        ``_eject_manual_hint`` names Claude Desktop's config for every kind it
        does not recognize, so a refused Cursor eject would have told the
        operator to hand-edit a file the entry is not in.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        hint = proxy_mod._eject_manual_hint("cursor-tool", kind, None, {"command": "node"})

        assert expected_file in hint
        assert str(proxy_mod._desktop_config_path()) not in hint
        # The payload is the point of this helper: hand-editing is the only
        # route for these, so the operator must not have to rebuild it.
        assert '"cursor-tool"' in hint
        assert '"command": "node"' in hint

    def test_the_manual_eject_hint_uses_the_recorded_project_path(self):
        """``cursor-project`` records which checkout it came from — name it."""
        from memtomem_stm.cli import proxy as proxy_mod

        hint = proxy_mod._eject_manual_hint(
            "cursor-tool", "cursor-project", "/repo/.cursor/mcp.json", {"command": "node"}
        )

        assert "/repo/.cursor/mcp.json" in hint

    def test_the_manual_eject_hint_escapes_a_hostile_name(self):
        """Same display rule as every other branch of this helper (#755).

        Pinned as parity with the Desktop branch rather than as a spelling:
        the escaping is `json.dumps` plus `_disp`, and asserting the output
        of that pair by hand would just restate it.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        payload = {"command": "node"}
        cursor = proxy_mod._eject_manual_hint("bad\nname", "cursor-user", None, payload)
        desktop = proxy_mod._eject_manual_hint("bad\nname", "claude-desktop", None, payload)

        assert "\n" not in cursor
        rendered = cursor.split("under mcpServers: ", 1)[1]
        assert rendered == desktop.split("under mcpServers: ", 1)[1]

    def test_the_manual_hint_still_names_the_desktop_file(self):
        """Positive control for the branch the guard sits in front of."""
        from memtomem_stm.cli import proxy as proxy_mod

        hint = proxy_mod._eject_manual_hint(
            "desk-tool", "claude-desktop", None, {"command": "node"}
        )

        assert str(proxy_mod._desktop_config_path()) in hint

    def test_a_backup_row_never_suggests_an_unmanaged_retry_target(self, tmp_path, monkeypatch):
        """A row eject cannot act on must not be rendered as advice.

        Prune no longer writes one for an unmanaged source, but the log is
        append-only and predates that rule, so a legacy row can still name a
        `cursor-*` kind — and `--to cursor-user` is rejected outright.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        backup = tmp_path / "pruned_upstreams.json"

        def _seed(kind: str) -> None:
            backup.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": [
                            {
                                "name": "tool",
                                "source": {"kind": kind},
                                "original": {"command": "node"},
                                "pruned_at": "2026-09-01T00:00:00Z",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

        monkeypatch.setattr(proxy_mod, "_pruned_backup_path", lambda: backup)

        def _plan_error(kind: str) -> str:
            _seed(kind)
            plan = proxy_mod._resolve_eject_plan(
                "tool",
                {"command": "node", "prefix": "c"},
                None,
                proxy_config=tmp_path / "stm_proxy.json",
                force=False,
                allow_argv_secrets=False,
                interactive=False,
            )
            assert plan.error is not None
            return plan.error

        # Positive control: a managed row IS rendered as a retry target, so a
        # silent branch cannot be mistaken for the guard working.
        assert "`--to claude-user`" in _plan_error("claude-user")
        assert "--to cursor-user" not in _plan_error("cursor-user")

    def test_the_prune_preview_does_not_promise_a_cursor_removal(
        self, runner, config, monkeypatch, tmp_path
    ):
        """A dry run must not list an entry it is guaranteed to fail on (#955).

        The preview, the confirm prompt and the ``--json`` plan come from one
        iteration so they cannot disagree — which also means one false row
        appears in all three.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "cursor-tool": {"prefix": "c", "transport": "stdio", "command": "npx"},
                        "desk-tool": {"prefix": "d", "transport": "stdio", "command": "npx"},
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            proxy_mod,
            "_discover_candidates",
            lambda _cwd: [
                _cand(
                    "cursor-tool", "Cursor (user)", entry={"transport": "stdio", "command": "npx"}
                ),
                _cand(
                    "desk-tool", "Claude Desktop", entry={"transport": "stdio", "command": "npx"}
                ),
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--dry-run", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["planned"] == [{"name": "desk-tool", "source": "Claude Desktop"}]
        assert [(r["name"], r["source"]) for r in payload["manual"]] == [
            ("cursor-tool", "Cursor (user)")
        ]
        assert "~/.cursor/mcp.json" in payload["manual"][0]["hint"]

    def test_eject_still_accepts_a_managed_target(self):
        """Positive control for the same refusal."""
        from memtomem_stm.cli.proxy import _parse_eject_to

        spec, path = _parse_eject_to("claude-user")
        assert spec.kind == "claude-user"
        assert path is None


class TestAddFromClientsNonInteractive:
    """`mms add --from-clients --all/--select` (#817) — the scripted path.

    Both flags replace the selection prompt *and* the per-server prefix
    prompt, so a CI caller never has to drive stdin (where a stray line
    silently became the prefix). None of these tests pass ``input=``: any
    surviving prompt would hit EOF and fail the run, which is the point.
    """

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    def _two_candidates(self):
        return [
            _cand(
                "filesystem",
                "Claude Code (user)",
                raw={"command": "npx", "args": ["-y", "@fs"]},
                # Deliberately not the label's own kind: ``OriginSource.kind``
                # is an open string, and one origin block asserts this value
                # round-trips verbatim from the candidate.
                source_ref={"kind": "claude-code-user"},
            ),
            _cand(
                "github",
                "Claude Desktop",
                raw={"command": "npx", "args": ["-y", "@gh"]},
            ),
        ]

    def _repo_local_candidate(self):
        return _cand(
            "repo-server",
            ".mcp.json (project)",
            raw={"command": "untrusted-command"},
            source_ref={"kind": "mcp-json", "path": "/repo/.mcp.json"},
        )

    @pytest.mark.parametrize(
        "selection",
        [["--all"], ["--select", "repo-server"]],
    )
    def test_project_local_import_requires_explicit_ack_before_side_effects(
        self, runner, config, monkeypatch, selection
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._repo_local_candidate()])
        before = config.read_bytes()

        async def probe_must_not_run(*_args, **_kwargs):
            raise AssertionError("project-local server was probed before consent")

        monkeypatch.setattr(proxy_mod, "_probe_servers", probe_must_not_run)
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *selection, "--validate", *_cfg_args(config)],
        )

        assert result.exit_code == 2, result.output
        assert "--allow-project-configs" in result.output
        assert config.read_bytes() == before

    def _cursor_repo_local_candidate(self):
        return _cand(
            "cursor-repo-server",
            "Cursor (project)",
            raw={"command": "untrusted-command"},
            source_ref={"kind": "cursor-project", "path": "/repo/.cursor/mcp.json"},
        )

    def test_a_cursor_project_entry_is_gated_like_mcp_json(self, runner, config, monkeypatch):
        """The gate keys on the repo-local marker, not on one label (#955).

        Both files live in the checkout and can name a command it supplies, so
        selecting either is not by itself consent to run it.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._cursor_repo_local_candidate()])
        before = config.read_bytes()

        async def probe_must_not_run(*_args, **_kwargs):
            raise AssertionError("project-local server was probed before consent")

        monkeypatch.setattr(proxy_mod, "_probe_servers", probe_must_not_run)
        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--json", "--validate", *_cfg_args(config)],
        )

        assert result.exit_code == 2, result.output
        payload = json.loads(result.stdout)
        assert payload["error"] == "project_config_ack_required"
        assert payload["names"] == ["cursor-repo-server"]
        assert config.read_bytes() == before

    def test_project_local_json_gate_is_atomic_for_mixed_batch(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [self._two_candidates()[0], self._repo_local_candidate()],
        )
        before = config.read_bytes()

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--json", *_cfg_args(config)],
        )

        assert result.exit_code == 2, result.output
        payload = json.loads(result.stdout)
        assert payload["error"] == "project_config_ack_required"
        assert payload["names"] == ["repo-server"]
        assert config.read_bytes() == before

    def test_project_local_import_with_ack_succeeds(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._repo_local_candidate()])

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--allow-project-configs",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"repo-server"}

    def test_all_imports_every_candidate_without_prompting(self, runner, config, monkeypatch):
        """No stdin at all → both candidates land with suggested prefixes."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Tool prefix" not in result.output  # the prefix prompt never ran
        assert "Added 2 server" in result.output

        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"filesystem", "github"}
        assert servers["filesystem"]["prefix"] == "filesystem"
        assert servers["github"]["prefix"] == "github"
        # Provenance is recorded exactly as the interactive path records it.
        assert servers["filesystem"]["origin"]["source"]["kind"] == "claude-code-user"

    def test_all_never_prompts_even_on_a_tty(self, runner, config, monkeypatch):
        """The gate is the flag, not the terminal: with `_should_use_tui`
        forced True the run must still complete on empty stdin. Without the
        flag that same setup would sit on the questionary selector."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        def boom(*_a, **_kw):  # pragma: no cover - must never run
            raise AssertionError("interactive selection reached in --all mode")

        monkeypatch.setattr(proxy_mod, "_pick_imports", boom)
        monkeypatch.setattr(proxy_mod, "_pick_imports_tui", boom)
        monkeypatch.setattr(proxy_mod, "_prompt_prefix", boom)

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert len(json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]) == 2

    def test_auto_prefix_suffixes_around_an_existing_prefix(self, runner, config, monkeypatch):
        """The suggested prefix collides with one already in the config. The
        interactive path re-prompts; here the deterministic rule applies the
        numeric suffix instead of writing a config the runtime would refuse
        to load (duplicate prefixes are a hard load error)."""
        self._seed_config(
            config,
            {"other": {"prefix": "filesystem", "transport": "stdio", "command": "old"}},
        )
        self._stub_candidates(monkeypatch, self._two_candidates()[:1])

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert servers["filesystem"]["prefix"] == "filesystem2"

    def test_auto_prefix_truncates_an_over_budget_name(self, runner, config, monkeypatch):
        """A name longer than the tool-name budget has no valid prefix to
        suggest. With nobody to re-prompt, truncate to the hard limit and
        warn — saving it would make every proxied tool name overflow."""
        from memtomem_stm.proxy import prefixes, tool_name_budget

        hard_limit = tool_name_budget.prefix_hard_limit()
        long_name = "x" * (hard_limit + 20)
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(long_name, "X", entry={"transport": "stdio", "command": "npx"}),
            ],
        )

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"][long_name]
        assert len(saved["prefix"]) <= hard_limit
        assert prefixes.prefix_format_error(saved["prefix"]) is None
        assert "leaves only" in result.output  # budget warning surfaced

    def test_auto_prefix_stays_within_budget_past_a_two_digit_suffix(
        self, runner, config, monkeypatch
    ):
        """#825: truncation reserved a fixed two characters for the collision
        suffix, which covers ``2``-``99`` and nothing beyond. Names that all
        truncate to the same base drive the suffix to three digits, and the
        hundredth one overflowed the hard limit — silently, because this path
        has no prompt to re-run. Anything under 100 collisions passes either
        way, so the count is the test."""
        from memtomem_stm.proxy import prefixes, tool_name_budget

        hard_limit = tool_name_budget.prefix_hard_limit()
        # Identical for the first hard_limit characters, unique in full, so
        # every candidate truncates onto one base and collides there.
        names = [("x" * hard_limit) + f"{index:05d}" for index in range(120)]
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [_cand(name, "X", entry={"transport": "stdio", "command": "npx"}) for name in names],
        )

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert len(servers) == len(names)
        saved = {name: entry["prefix"] for name, entry in servers.items()}
        over_budget = {name: prefix for name, prefix in saved.items() if len(prefix) > hard_limit}
        assert not over_budget, (
            f"prefixes above the {hard_limit}-char hard limit: "
            f"{ {name: (prefix, len(prefix)) for name, prefix in over_budget.items()} }"
        )
        for prefix in saved.values():
            assert prefixes.prefix_format_error(prefix) is None
        # Truncation must not collapse distinct servers onto one prefix — the
        # runtime refuses a config with duplicates.
        assert len(set(saved.values())) == len(names)

    def test_auto_prefix_keeps_the_two_char_reservation_below_the_overflow(
        self, runner, config, monkeypatch
    ):
        """The #825 fix must not spend tool-name budget on cases that never
        overflowed. Truncation has always reserved two characters for the
        collision suffix, so an over-budget name with no collisions resolves
        two characters below the hard limit — and a 3-char upstream tool
        still composes. Widening the reservation to the full limit would
        keep every prefix "legal" while silently dropping those tools."""
        from memtomem_stm.proxy import tool_name_budget

        hard_limit = tool_name_budget.prefix_hard_limit()
        long_name = "x" * (hard_limit + 20)
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(long_name, "X", entry={"transport": "stdio", "command": "npx"}),
            ],
        )

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        prefix = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"][long_name][
            "prefix"
        ]
        assert len(prefix) == hard_limit - 2
        assert not tool_name_budget.overflows(prefix, "abc")

    def test_select_imports_only_the_named_servers(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(
            cli, ["add", "--from-clients", "--select", "github", *_cfg_args(config)]
        )
        assert result.exit_code == 0, result.output
        assert set(json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]) == {"github"}

    def test_select_accepts_commas_and_repetition(self, runner, config, monkeypatch):
        """``--select a,b`` and ``--select a --select b`` are the same request;
        a name repeated across both spellings imports once."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--select",
                "filesystem,github",
                "--select",
                "github",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Added 2 server" in result.output
        assert set(json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]) == {
            "filesystem",
            "github",
        }

    def test_select_unknown_name_aborts_before_writing_anything(self, runner, config, monkeypatch):
        """A name no client advertises is a typo. Importing the names that
        *did* resolve would leave the caller with a half-applied request they
        never asked for, so nothing is written."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())
        before = config.read_bytes()

        result = runner.invoke(
            cli, ["add", "--from-clients", "--select", "github,typo", *_cfg_args(config)]
        )
        assert result.exit_code == 1, result.output
        assert "not found to import: typo" in result.output
        assert config.read_bytes() == before

    def test_select_already_registered_is_a_skip_not_an_error(self, runner, config, monkeypatch):
        """Re-running the same scripted import must stay idempotent: the
        server is already there, so warn and exit 0 rather than fail the
        pipeline on its second run."""
        self._seed_config(
            config,
            {"github": {"prefix": "gh", "transport": "stdio", "command": "npx"}},
        )
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(
            cli, ["add", "--from-clients", "--select", "github", *_cfg_args(config)]
        )
        assert result.exit_code == 0, result.output
        assert "Skipping: 'github'" in result.output
        assert "All discovered servers are already registered." in result.output
        # The unselected candidate is neither imported nor mentioned.
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert set(servers) == {"github"}
        assert "filesystem" not in result.output

    def test_all_and_select_are_mutually_exclusive(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [])

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--select", "x", *_cfg_args(config)]
        )
        assert result.exit_code == 2, result.output
        assert "--all cannot be combined with --select" in result.output

    @pytest.mark.parametrize("flag", [["--all"], ["--select", "x"]])
    def test_selection_flags_require_from_clients(self, runner, config, monkeypatch, flag):
        """On the manual single-server path these flags have no meaning; a
        silent no-op would hide the mistake."""
        self._seed_config(config, {})

        result = runner.invoke(
            cli, ["add", "srv", "--prefix", "s", "--command", "x", *flag, *_cfg_args(config)]
        )
        assert result.exit_code == 2, result.output
        assert "--all / --select require --from-clients" in result.output

    def test_json_payload_lists_imports_and_redacts_secrets(self, runner, config, monkeypatch):
        """stdout carries exactly one document; env values are masked because
        --json output is routinely piped into CI logs."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "github",
                    "Claude Desktop",
                    entry={
                        "transport": "stdio",
                        "command": "npx",
                        "env": {"GITHUB_TOKEN": "ghp_supersecret"},
                    },
                ),
            ],
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 0, result.output

        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["mode"] == "from_clients"
        assert payload["validated"] is False
        assert payload["prune"] is None
        assert [row["name"] for row in payload["imported"]] == ["github"]
        assert payload["imported"][0]["prefix"] == "github"
        assert payload["imported"][0]["source"] == "Claude Desktop"
        assert "ghp_supersecret" not in result.stdout
        # ...but the real value still reached the config.
        servers = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
        assert servers["github"]["env"]["GITHUB_TOKEN"] == "ghp_supersecret"

    def test_json_reports_skips_with_an_empty_import_list(self, runner, config, monkeypatch):
        """Nothing left to import is success, not failure — and the payload
        says *why* each name produced no import."""
        self._seed_config(
            config,
            {"github": {"prefix": "gh", "transport": "stdio", "command": "npx"}},
        )
        self._stub_candidates(monkeypatch, self._two_candidates()[1:])

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 0, result.output

        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["imported"] == []
        assert payload["skipped"] == [{"name": "github", "reason": "already_registered"}]

    def test_json_unknown_select_uses_the_failure_envelope(self, runner, config, monkeypatch):
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(
            cli, ["add", "--from-clients", "--select", "typo", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 1, result.output

        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "unknown_server"
        assert payload["unknown"] == ["typo"]
        assert payload["available"] == ["filesystem", "github"]

    def test_json_still_rejected_without_a_selection_flag(self, runner, config, monkeypatch):
        """Bare `--from-clients --json` stays a usage error: a formatting flag
        must not turn the selection prompt into a guess about what to import."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        result = runner.invoke(cli, ["add", "--from-clients", "--json", *_cfg_args(config)])
        assert result.exit_code == 2, result.output
        assert "pass --all or --select" in result.output

    def test_json_validate_records_probe_outcome_per_server(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates())

        async def fake_probe_servers(servers, timeout):
            return {
                "filesystem": _probe_ok(tools=7),
                "github": StagedProbeResult(
                    stage=ProbeStage.CONFIGURED, error="connection refused"
                ),
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--json",
                "--validate",
                "--save-unverified",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code == 0, result.output

        payload = json.loads(result.stdout)
        assert payload["validated"] is True
        rows = {row["name"]: row for row in payload["imported"]}
        assert rows["filesystem"]["reachable"] is True
        assert rows["filesystem"]["tools_reachable"] == 7
        assert rows["github"]["reachable"] is False
        assert rows["github"]["tools_reachable"] is None
        # Explicit acknowledgement preserves the force-save path.
        assert any("connection refused" in w for w in payload["warnings"])
        assert set(json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]) == {
            "filesystem",
            "github",
        }

    def test_bulk_validate_failure_is_atomic_by_default(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {"existing": {"prefix": "old", "command": "old"}})
        self._stub_candidates(monkeypatch, self._two_candidates())

        async def fake_probe_servers(servers, timeout):
            return {
                "filesystem": _probe_ok(tools=7),
                "github": StagedProbeResult(
                    stage=ProbeStage.CONFIGURED,
                    error="connection refused",
                ),
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        before = config.read_bytes()
        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--json", "--validate", *_cfg_args(config)],
        )

        assert result.exit_code == 1, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is False
        assert payload["error"] == "validation_failed"
        assert payload["names"] == ["github"]
        assert payload["failures"][0]["stage"] == "configured"
        assert config.read_bytes() == before

    def test_prune_never_prompts_on_a_tty_in_scripted_mode(self, runner, config, monkeypatch):
        """Without --prune the scripted path falls straight through to the
        hint, even on a TTY: the confirm prompt would block a caller who has
        nobody at the keyboard."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates()[:1])
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        def boom(*_a, **_kw):  # pragma: no cover - must never run
            raise AssertionError("prune confirmation reached in --all mode")

        monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", boom)

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "claude mcp remove" in result.output  # hint-only fallback

    def test_json_prune_reports_removed_sources(self, runner, config, monkeypatch):
        """With explicit --prune consent the payload carries the outcome that
        the suppressed stdout block would have printed."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._two_candidates()[:1])
        monkeypatch.setattr(
            proxy_mod,
            "_prune_imported_candidates",
            lambda cands, pruned_at, proxy_config, allowed_sources=None: (
                [("filesystem", "Claude Code (user)")],
                [],
            ),
        )

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--prune", "--json", *_cfg_args(config)],
        )
        assert result.exit_code == 0, result.output

        payload = json.loads(result.stdout)
        assert payload["prune"] == {
            "pruned": [{"name": "filesystem", "source": "Claude Code (user)"}],
            "failed": [],
            "manual": [],
            "conflicts": [],
        }


_DESKTOP_MARKER = "__desktop_encode_probe__"


def _fail_encoding_the_desktop_document(monkeypatch) -> list[dict]:
    """Make ``_json_dumps`` raise only for the Desktop document (#1279).

    The add path saves the STM config and every prune row appends a backup
    through the same serializer before the Desktop writer runs, so a blanket
    patch fails at the wrong site. The marker key is written only into the
    test's Desktop file; the returned list records each injected failure.
    """
    from memtomem_stm.cli import proxy as proxy_mod

    real_dumps = proxy_mod._json_dumps
    fired: list[dict] = []

    def dumps(obj, *args, **kwargs):
        if isinstance(obj, dict) and _DESKTOP_MARKER in obj:
            fired.append(obj)
            raise RecursionError("private-canary")
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(proxy_mod, "_json_dumps", dumps)
    return fired


class TestAddFromClientsPrune:
    """`mms add --from-clients --prune` (and the TTY prompt variant) removes
    the direct registration from each source MCP client after a successful
    import, closing the dual-path gap #203 left warning-only. See #226."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        """Record `claude mcp remove` invocations; default to exit 0."""
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def _all_cc_candidates(self):
        """Candidate set covering every Claude Code scope the writer handles."""
        return [
            _cand("from-user", "Claude Code (user)", raw={"command": "npx", "args": ["-y", "@u"]}),
            _cand(
                "from-local", "Claude Code (project)", raw={"command": "npx", "args": ["-y", "@l"]}
            ),
            _cand("from-proj", ".mcp.json (project)", raw={"command": "npx", "args": ["-y", "@p"]}),
        ]

    @staticmethod
    def _cursor_candidate():
        return _cand("cursor-tool", "Cursor (user)", raw={"command": "npx", "args": ["-y", "@c"]})

    def test_json_reports_a_cursor_row_as_manual_not_failed(
        self, runner, config, monkeypatch, fake_claude
    ):
        """One row, one classification across both prune surfaces.

        Standalone ``prune`` has always called a Cursor row manual; the
        import-time path reported the same row under ``failed`` with an
        ``error``, so ``mms add --from-clients --prune --json`` announced a
        failure for something the code never attempts and a script branching
        on ``prune.failed`` treated a normal outcome as an error (#955 review).
        """
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._cursor_candidate()])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--prune", "--json", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["prune"]["pruned"] == []
        assert payload["prune"]["failed"] == []
        assert [(r["name"], r["source"]) for r in payload["prune"]["manual"]] == [
            ("cursor-tool", "Cursor (user)")
        ]
        assert "~/.cursor/mcp.json" in payload["prune"]["manual"][0]["hint"]
        assert "could not remove" not in result.stderr

    def test_json_mixed_import_prunes_only_the_writable_source(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Positive control: the manual split must not disarm the real writer."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._cursor_candidate(), self._all_cc_candidates()[0]])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--prune", "--json", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["prune"]["pruned"] == [{"name": "from-user", "source": "Claude Code (user)"}]
        assert payload["prune"]["failed"] == []
        assert [r["name"] for r in payload["prune"]["manual"]] == ["cursor-tool"]
        remove_calls = [
            call for call in fake_claude["calls"] if call[:3] == ["claude", "mcp", "remove"]
        ]
        assert remove_calls == [["claude", "mcp", "remove", "from-user", "-s", "user"]]

    def _interactive_import(self, runner, config, monkeypatch, candidates):
        """Run the TTY import path with pick stubbed (CliRunner vs questionary),
        returning ``(result, asked)`` where ``asked`` records prompt calls."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda cands: list(range(len(cands))))
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, candidates)
        asked: list[bool] = []

        def confirm(_cands, _writable, _manual):
            asked.append(True)
            return False

        monkeypatch.setattr(proxy_mod, "_confirm_prune_prompt", confirm)
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="\n" * len(candidates),  # accept each default prefix
        )
        return result, asked

    def test_no_prompt_when_the_whole_plan_is_manual(self, runner, config, monkeypatch):
        """Consent is for an action. Answering yes to a plan with nothing in it
        skipped the hint block and left the run reporting only what it could
        not do (#955 review)."""
        result, asked = self._interactive_import(
            runner, config, monkeypatch, [self._cursor_candidate()]
        )

        assert result.exit_code == 0, result.output
        assert asked == []
        assert "~/.cursor/mcp.json" in result.output
        assert "could not remove" not in result.output

    def test_the_prompt_still_fires_when_something_is_writable(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Positive control for the skip above."""
        result, asked = self._interactive_import(
            runner,
            config,
            monkeypatch,
            [self._cursor_candidate(), self._all_cc_candidates()[0]],
        )

        assert result.exit_code == 0, result.output
        assert asked == [True]

    def test_the_manual_rows_are_printed_after_a_real_prune(
        self, runner, config, monkeypatch, fake_claude
    ):
        """A pruned run must still say what it left behind, and where."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [self._cursor_candidate(), self._all_cc_candidates()[0]])

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--prune", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert "mms leaves these registrations in place" in result.output
        assert "~/.cursor/mcp.json" in result.output

    def test_prune_flag_shells_out_with_correct_scope_per_source(
        self, runner, config, monkeypatch, fake_claude
    ):
        """`--prune` invokes ``claude mcp remove <name> -s <scope>`` with the
        same scope-label mapping `_source_removal_hint` uses for the manual
        hint: user → user, project → local, .mcp.json → project."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, self._all_cc_candidates())

        result = runner.invoke(
            cli,
            # `.mcp.json (project)` is repo-local, so its scope can only be
            # exercised past the acknowledged trust gate.
            ["add", "--from-clients", "--prune", "--allow-project-configs", *_cfg_args(config)],
            input="all\n\n\n\n",  # pick all + accept each default prefix
        )
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        # One remove call per source. Argv = [claude, mcp, remove, <name>, -s, <scope>].
        pairs = {(c[3], c[5]) for c in argvs}
        assert pairs == {
            ("from-user", "user"),
            ("from-local", "local"),
            ("from-proj", "project"),
        }
        assert "Removed from source client(s)" in result.output

    def test_prune_flag_writes_desktop_json_atomically(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """Claude Desktop source → atomic JSON rewrite (no `claude` CLI call).
        Verifies the entry is deleted, the file stays valid JSON, and
        unrelated entries are preserved."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "from-desktop": {"command": "npx", "args": ["-y", "@d"]},
                        "keep-me": {"command": "other"},
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-desktop",
                    "Claude Desktop",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
                ),
            ],
        )

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        # Claude Desktop must not go through `claude mcp remove`.
        remove_calls = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert remove_calls == []

        updated = json.loads(desktop_path.read_text(encoding="utf-8"))
        assert "from-desktop" not in updated["mcpServers"]
        assert "keep-me" in updated["mcpServers"]

    def test_prune_flag_reports_a_desktop_document_too_deep_to_rewrite(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """An encoder RecursionError on the Desktop rewrite is a failed prune
        row, not a traceback, and the import stays (#1279)."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps(
                {
                    _DESKTOP_MARKER: True,
                    "mcpServers": {"from-desktop": {"command": "npx", "args": ["-y", "@d"]}},
                }
            ),
            encoding="utf-8",
        )
        before = desktop_path.read_bytes()
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-desktop",
                    "Claude Desktop",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
                ),
            ],
        )
        fired = _fail_encoding_the_desktop_document(monkeypatch)

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )

        assert result.exit_code == 0, result.output
        assert result.exception is None
        assert len(fired) == 1
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "from-desktop" in data["upstream_servers"]
        assert "could not remove 1 direct registration" in result.stderr
        assert (
            f"from-desktop (Claude Desktop): {desktop_path} is nested too deeply to rewrite"
            in result.stderr
        )
        assert "private-canary" not in result.output
        assert desktop_path.read_bytes() == before

    def test_prune_flag_nonfatal_on_failure_falls_back_to_manual_hint(
        self, runner, config, monkeypatch, fake_claude
    ):
        """A failing `claude mcp remove` must not roll back the import — the
        proxy config stays updated — and the user sees a warning plus the
        exact manual command to retry."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-user",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "args": ["-y", "@u"]},
                ),
            ],
        )
        fake_claude["script"] = [_FakeClaudeResult(returncode=1, stderr="boom")]

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        # Import was not rolled back.
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "from-user" in data["upstream_servers"]

        # Warning surfaces the failing entry and the manual command.
        assert "could not remove 1 direct registration" in result.output
        assert "boom" in result.output
        assert "claude mcp remove from-user -s user" in result.output

    def test_prune_flag_without_from_clients_is_usage_error(self, runner, config, monkeypatch):
        """`--prune` has no imported-candidate set to act on without
        ``--from-clients``; silently ignoring it would be surprising."""
        self._seed_config(config, {})
        result = runner.invoke(
            cli,
            [
                "add",
                "mysrv",
                "--prefix",
                "fs",
                "--command",
                "x",
                "--prune",
                *_cfg_args(config),
            ],
        )
        assert result.exit_code != 0
        assert "--prune requires --from-clients" in result.output

    def test_tty_prompt_default_no_falls_back_to_hint(
        self, runner, config, monkeypatch, fake_claude
    ):
        """On TTY without `--prune`, user gets a confirm prompt defaulting to
        No. Declining must skip the prune entirely and fall through to the
        #203 hint so the user still has a manual path forward.

        The pick step's questionary UI doesn't work under CliRunner, so we
        stub ``_pick_imports`` directly and force the TUI gate True — what
        we actually want to exercise is the prune prompt branch downstream
        of pick, not pick itself."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda cands: list(range(len(cands))))
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-user",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            # Inputs: prefix accept (\n), then decline prune (n\n).
            input="\nn\n",
        )
        assert result.exit_code == 0, result.output

        # No `claude mcp remove` calls — user declined.
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])
        # Hint still shown.
        assert "claude mcp remove from-user -s user" in result.output

    def test_tty_prompt_accept_prunes(self, runner, config, monkeypatch, fake_claude):
        """On TTY, accepting the prompt prunes exactly like `--prune`. Stubs
        ``_pick_imports`` for the same CliRunner-vs-questionary reason as
        the default-No test above."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda cands: list(range(len(cands))))
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-user",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="\ny\n",
        )
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert argvs == [["claude", "mcp", "remove", "from-user", "-s", "user"]]
        assert "Removed from source client(s)" in result.output

    def test_non_tty_without_flag_keeps_existing_hint_only_behavior(
        self, runner, config, monkeypatch, fake_claude
    ):
        """CliRunner stdin is non-TTY by default. Without `--prune` the prompt
        must not fire and the #203 warning-only behavior must be preserved —
        regression guard against accidentally flipping the default."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "from-user",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])
        assert "claude mcp remove from-user -s user" in result.output
        # Confirm prompt text must NOT appear — no silent auto-prune.
        assert "Remove from source(s)?" not in result.output

    def test_prune_acts_on_duplicate_in_sources_too(self, runner, config, monkeypatch, fake_claude):
        """A candidate registered in more than one source is listed with
        `duplicate_in`; `--prune` must remove it from every source, not just
        the primary one, otherwise the dual-path survives."""
        self._seed_config(config, {})
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                    duplicates=(
                        _cand(
                            "filesystem",
                            "Claude Code (project)",
                            entry={"transport": "stdio", "command": "npx"},
                        ),
                    ),
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        pairs = {(c[3], c[5]) for c in argvs}
        assert pairs == {("filesystem", "user"), ("filesystem", "local")}


# ── prune command ────────────────────────────────────────────────────────


class TestPruneCommand:
    """``mms prune`` — standalone post-hoc pruner for the ``init``-only dual-reg
    gap. Covers the same writer surface as ``mms add --import --prune`` (see
    ``TestAddFromClientsPrune``) plus its own argument/TTY contract."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, server_names: list[str]) -> None:
        servers = {n: {"prefix": n, "transport": "stdio", "command": "npx"} for n in server_names}
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_help_shows_preview_then_prune_examples(self, runner):
        result = runner.invoke(cli, ["prune", "--help"])

        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert "Examples:" in [line.strip() for line in lines]
        example_lines = [line for line in lines if line.strip().startswith("mms ")]
        examples = [line.strip() for line in example_lines]
        assert examples == [
            "mms prune --all --dry-run",
            "mms prune --all --dry-run --json",
            "mms prune filesystem",
            "mms prune --all --yes",
        ]
        # The ``\b`` block prints verbatim, so nothing else keeps it narrow.
        assert all(len(line) <= 80 for line in example_lines)
        # Click rewraps the prose, so compare it with the whitespace joined.
        text = " ".join(result.output.split())
        assert (
            "Removes the direct registration from the client config; the upstream "
            "stays in STM's config. Preview with --dry-run first."
        ) in text
        assert (
            "The upstream stays in STM's config; prune may only update its recorded origin."
        ) in text
        assert "STM's own config is not touched" not in text
        # Parse (never run) each example, so a renamed or removed flag fails here.
        for example in examples:
            with cli.commands["prune"].make_context("prune", shlex.split(example)[2:]):
                pass

    def test_no_args_is_usage_error(self, runner, config):
        """Destructive command with no scope: refuse instead of "everything"."""
        self._seed_config(config, [])
        result = runner.invoke(cli, ["prune", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "Pass upstream NAMES or --all" in result.output

    def test_all_with_names_is_usage_error(self, runner, config):
        """``--all`` is the explicit "everything" flag; combining with NAMES
        is an ambiguous request rather than a silent override."""
        self._seed_config(config, [])
        result = runner.invoke(cli, ["prune", "--all", "foo", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "--all cannot be combined with explicit NAMES" in result.output

    def test_missing_config_errors_with_init_hint(self, runner, tmp_path):
        """Pointing at a non-existent config is a cold-start signal — surface
        the init hint rather than failing on _load's generic empty-dict path."""
        result = runner.invoke(cli, ["prune", "--all", "--config", str(tmp_path / "nope.json")])
        assert result.exit_code != 0
        assert "config not found" in result.output
        assert "mms init" in result.output

    def test_no_upstream_servers_early_returns(self, runner, config):
        """Empty STM config: no-op exit 0, not an error."""
        self._seed_config(config, [])
        result = runner.invoke(cli, ["prune", "--all", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "No upstream servers configured" in result.output

    def test_no_dual_registered_early_returns(self, runner, config, monkeypatch):
        """STM has upstreams but none are in source clients → clean no-op."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [])  # source clients discovered: none
        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "No dual-registered upstreams found" in result.output

    def test_names_filter_prunes_only_requested(self, runner, config, monkeypatch, fake_claude):
        """Explicit NAMES must act only on the named subset — unrelated
        dual-reg servers stay put."""
        self._seed_config(config, ["docs-langchain", "langfuse-docs", "other"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
                _cand(
                    "langfuse-docs",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "docs-langchain", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        names = [c[3] for c in argvs]
        assert names == ["docs-langchain"]

    def test_unknown_name_errors_before_any_write(self, runner, config, monkeypatch, fake_claude):
        """Any NAMES entry that isn't dual-registered fails the whole command
        up front — half-applied writes are worse than a rejection."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli, ["prune", "docs-langchain", "not-a-thing", "--yes", *_cfg_args(config)]
        )
        assert result.exit_code != 0
        assert "not dual-registered" in result.output
        assert "not-a-thing" in result.output
        # Safety: docs-langchain was valid, but because one name was invalid
        # we abort before any prune writes fire.
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_all_prunes_every_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """``--all`` = every (STM upstream ∩ source client) pair pruned from
        the source that advertises it."""
        self._seed_config(config, ["a", "b"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}),
                _cand("b", ".mcp.json (project)", entry={"transport": "stdio", "command": "npx"}),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        pairs = {(c[3], c[5]) for c in argvs}
        assert pairs == {("a", "user"), ("b", "project")}

    def test_dry_run_shows_preview_without_writes_or_prompt(
        self, runner, config, monkeypatch, fake_claude
    ):
        """``--dry-run`` must not shell out to ``claude`` or prompt — the
        preview is for scripts that want to surface what *would* happen."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", "--dry-run", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Dry run" in result.output
        assert "docs-langchain" in result.output
        assert "Claude Code (user)" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_non_tty_without_yes_errors(self, runner, config, monkeypatch, fake_claude):
        """CliRunner stdin is non-TTY; without ``--yes`` we must error out
        rather than silently accept a destructive default or hang on a
        prompt that has no way to be answered."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "no TTY" in result.output
        assert "--yes" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_tty_prompt_accept_prunes(self, runner, config, monkeypatch, fake_claude):
        """TTY path: prompt fires, default No but explicit ``y`` accepts."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", *_cfg_args(config)], input="y\n")
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert argvs == [["claude", "mcp", "remove", "docs-langchain", "-s", "user"]]

    def test_tty_prompt_decline_no_writes(self, runner, config, monkeypatch, fake_claude):
        """TTY path + No → clean exit, no writes. Default No is load-bearing
        for destructive opt-in semantics."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", *_cfg_args(config)], input="n\n")
        assert result.exit_code == 0, result.output
        assert "Aborted" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_duplicate_in_sources_all_pruned(self, runner, config, monkeypatch, fake_claude):
        """A name registered in multiple sources (``source`` + ``duplicate_in``)
        must be removed from every source or the dual-path survives."""
        self._seed_config(config, ["filesystem"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "filesystem",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                    duplicates=(
                        _cand(
                            "filesystem",
                            "Claude Code (project)",
                            entry={"transport": "stdio", "command": "npx"},
                        ),
                    ),
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        pairs = {(c[3], c[5]) for c in argvs}
        assert pairs == {("filesystem", "user"), ("filesystem", "local")}

    def test_preview_pads_names_by_their_displayed_width(
        self, runner, config, monkeypatch, fake_claude
    ):
        """This preview is the only table in the CLI whose column width is
        computed rather than a literal, and the consent prompt that follows
        is the user's last look before entries are removed from their other
        clients. Measuring the stored name would pad the escaped one too
        narrow and ragged the detail column (#755), so the width comes from
        the displayed form."""
        self._seed_config(config, ["clean", "ev\ril"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "clean", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}
                ),
                _cand(
                    "ev\ril", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", "--dry-run", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "\r" not in result.output

        rows = [ln for ln in result.output.splitlines() if "[stdio] npx" in ln]
        assert len(rows) == 2
        assert any(ln.lstrip().startswith("ev\\u000Dil") for ln in rows)
        assert len({ln.index("[stdio]") for ln in rows}) == 1

    def test_divergent_identity_not_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """Same name in STM and source client but different command → the
        user has two intentionally distinct servers sharing a name, not a
        dual-reg. Pruning the source entry would clobber unrelated config;
        ``_find_dual_registered`` must skip it (mirrors the name+signature
        dedup ``mms add --import`` uses in the other direction)."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "docs": {
                            "prefix": "docs",
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["-y", "@me/stm-imported"],
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        # Source client has a server also called ``docs`` but wired to a
        # completely different command — treat as a separate registration.
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs",
                    "Claude Code (user)",
                    entry={
                        "transport": "stdio",
                        "command": "python",
                        "args": ["-m", "unrelated_server"],
                    },
                ),
            ],
        )
        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_divergent_env_not_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """Same command, different database URL: the source holds a server
        this upstream is not, so prune leaves it alone (#983)."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "db": {
                            "prefix": "db",
                            "transport": "stdio",
                            "command": "npx",
                            "env": {"DB": "staging"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "env": {"DB": "prod"}},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_matching_env_is_still_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """Positive control for the two tests around it: identical env on
        both sides still collapses the dual path."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "db": {
                            "prefix": "db",
                            "transport": "stdio",
                            "command": "npx",
                            "env": {"DB": "prod"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "db",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx", "env": {"DB": "prod"}},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert [(c[3], c[5]) for c in argvs] == [("db", "user")]

    def test_divergent_headers_not_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """The HTTP half of the same rule: one URL, two credentials."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "api": {
                            "prefix": "api",
                            "transport": "streamable_http",
                            "url": "https://x/mcp",
                            "headers": {"Authorization": "Bearer stm"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "api",
                    "Claude Code (user)",
                    entry={
                        "transport": "streamable_http",
                        "url": "https://x/mcp",
                        "headers": {"Authorization": "Bearer host"},
                    },
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_an_unreadable_env_block_is_not_pruned(self, runner, config, monkeypatch, fake_claude):
        """A present-but-unreadable block is a claim this build cannot read,
        so the destructive side refuses it — the #955 rule, now covering the
        fields #983 added to identity. The server rejects such a config on
        load, but the CLI reads it without validation."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "db": {
                            "prefix": "db",
                            "transport": "stdio",
                            "command": "npx",
                            "env": ["DB=prod"],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [_cand("db", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"})],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_divergent_cwd_not_dual_registered(self, runner, config, monkeypatch, fake_claude):
        """The same relative command in another checkout is not a prune target."""
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "cwd": "/repo/a",
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-tool",
                    "Cursor (project)",
                    entry={"transport": "stdio", "command": "./run.sh", "cwd": "/repo/b"},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_a_cwd_only_on_the_stm_side_is_still_dual_registered(
        self, runner, config, monkeypatch, fake_claude
    ):
        """A host config cannot record a cwd, so STM's own must not exclude it.

        ``cwd`` is a documented upstream field a user can hand-edit into
        ``stm_proxy.json``, and a Cursor-project import writes one. Requiring
        it on both sides made ``mms prune`` call such an entry
        "not dual-registered" and refuse to collapse the dual path
        (#955 review).
        """
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "cwd": "/repo/a",
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-tool",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "repo-tool", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "not dual-registered" not in result.output
        remove_calls = [
            call for call in fake_claude["calls"] if call[:3] == ["claude", "mcp", "remove"]
        ]
        assert remove_calls == [["claude", "mcp", "remove", "repo-tool", "-s", "user"]]

    def test_a_repo_local_row_from_another_checkout_is_not_dual_registered(
        self, runner, config, monkeypatch, fake_claude
    ):
        """A checkout-scoped source states a cwd even without the field.

        ``.mcp.json`` / a Claude Code project slot / ``.cursor/mcp.json`` are
        found in the checkout the client launches them from, so an STM entry
        rooted at another checkout is a different server. Treating the absent
        field as "unknown" here let ``mms prune`` run from the second checkout
        and delete that checkout's unrelated entry (#955 review 2).
        """
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "cwd": "/repo/a",
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-tool",
                    ".mcp.json (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_a_repo_local_row_in_this_checkout_is_dual_registered(
        self, runner, config, monkeypatch, fake_claude, tmp_path
    ):
        """Positive control: the implied cwd must match its own checkout.

        Without this the guard above would read as "never prune a repo-local
        source", which is not the rule — the rule is that the checkout is part
        of the identity.
        """
        monkeypatch.chdir(tmp_path)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "repo-tool": {
                            "prefix": "repo",
                            "transport": "stdio",
                            "command": "./run.sh",
                            "cwd": str(tmp_path.resolve()),
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-tool",
                    ".mcp.json (project)",
                    entry={"transport": "stdio", "command": "./run.sh"},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        remove_calls = [
            call for call in fake_claude["calls"] if call[:3] == ["claude", "mcp", "remove"]
        ]
        assert remove_calls == [["claude", "mcp", "remove", "repo-tool", "-s", "project"]]

    def test_a_cursor_project_cwd_still_reaches_the_manual_row(
        self, runner, config, monkeypatch, fake_claude
    ):
        """The mirror case: the cwd is on the *candidate* side.

        A route-created STM entry records none, so an identity rule that
        demanded a match on both sides dropped the Cursor row out of the dual
        set entirely — and with it the manual-edit hint that is the whole
        remediation for a source nothing here writes.
        """
        self._seed_config(config, ["repo-tool"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "repo-tool",
                    "Cursor (project)",
                    entry={"transport": "stdio", "command": "npx", "cwd": "/repo/a"},
                )
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["planned"] == []
        assert [(r["name"], r["source"]) for r in payload["manual"]] == [
            ("repo-tool", "Cursor (project)")
        ]
        assert ".cursor/mcp.json" in payload["manual"][0]["hint"]

    def test_dry_run_with_names_filters_before_preview(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Scope selection (NAMES) and preview-only (--dry-run) compose:
        the preview must show only the named subset and still make no
        writes. Lock in the contract so future refactors can't accidentally
        preview the full set when the user asked for one."""
        self._seed_config(config, ["a", "b"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand("a", "Claude Code (user)", entry={"transport": "stdio", "command": "npx"}),
                _cand("b", ".mcp.json (project)", entry={"transport": "stdio", "command": "npx"}),
            ],
        )
        result = runner.invoke(cli, ["prune", "a", "--dry-run", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Dry run" in result.output
        # Header should reflect the filtered count, not the full 2.
        assert "Dual-registered upstream(s): 1" in result.output
        assert "Claude Code (user)" in result.output
        assert ".mcp.json (project)" not in result.output
        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])

    def test_partial_failure_exits_nonzero_with_manual_hint(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Unlike ``mms add --import --prune`` (import stays if prune fails,
        exit 0), ``mms prune`` is *only* pruning — a failure is the whole
        job failing and must surface via a non-zero exit for scripting.
        The manual-command hint is still printed so the user can recover."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        fake_claude["script"] = [_FakeClaudeResult(returncode=1, stderr="boom")]

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "could not remove 1 direct registration" in result.output
        assert "boom" in result.output
        assert "claude mcp remove docs-langchain -s user" in result.output

    def test_failure_line_escapes_the_host_clis_stderr(
        self, runner, config, monkeypatch, fake_claude
    ):
        """The failure line quotes whatever the host client's CLI wrote to
        stderr — a subprocess we invoked, not a value from any config
        (#755). It renders on the way out of a partially-completed prune,
        which is exactly when the user is reading for what survived."""
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        fake_claude["script"] = [
            _FakeClaudeResult(returncode=1, stderr="boom\rRemoved from source client(s):")
        ]

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "boom\\u000DRemoved from source client(s):" in result.output
        assert "\r" not in result.output

    # ── --json result summary (#614) ──

    @staticmethod
    def _dual_candidate():
        return _cand("docs-langchain", "Claude Code (user)", raw={"command": "npx"})

    def test_json_dry_run_shape_and_no_writes(self, runner, config, monkeypatch, fake_claude):
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [self._dual_candidate()])
        result = runner.invoke(cli, ["prune", "--all", "--dry-run", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["action"] == "prune" and data["ok"] is True and data["dry_run"] is True
        assert data["planned"] == [{"name": "docs-langchain", "source": "Claude Code (user)"}]
        assert data["manual"] == []
        assert data["pruned"] == [] and data["failed"] == []
        assert fake_claude["calls"] == []

    def test_json_without_yes_refuses_with_exit_2(self, runner, config, monkeypatch, fake_claude):
        """--json never prompts — even where the TTY path would confirm —
        because a formatting flag must not authorize destructive writes."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [self._dual_candidate()])
        result = runner.invoke(cli, ["prune", "--all", "--json", *_cfg_args(config)])
        assert result.exit_code == 2
        data = json.loads(result.stdout)
        assert data["ok"] is False and data["error"] == "confirmation_required"
        assert fake_claude["calls"] == []

    def test_json_success_shape(self, runner, config, monkeypatch, fake_claude):
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [self._dual_candidate()])
        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is True and data["dry_run"] is False
        assert data["manual"] == []
        assert data["pruned"] == [{"name": "docs-langchain", "source": "Claude Code (user)"}]
        assert data["failed"] == []

    def test_json_manual_only_cursor_is_not_executed_or_failed(self, runner, config, monkeypatch):
        """A manual-only plan is a successful no-op, not a failed attempt."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, ["cursor-tool"])
        self._stub_candidates(
            monkeypatch,
            [_cand("cursor-tool", "Cursor (user)", entry={"transport": "stdio", "command": "npx"})],
        )

        def fail_if_called(*_args, **_kwargs):
            raise AssertionError("manual-only source reached the prune writer")

        monkeypatch.setattr(proxy_mod, "_prune_from_source", fail_if_called)
        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["planned"] == []
        assert data["pruned"] == []
        assert data["failed"] == []
        assert [(row["name"], row["source"]) for row in data["manual"]] == [
            ("cursor-tool", "Cursor (user)")
        ]
        assert "~/.cursor/mcp.json" in data["manual"][0]["hint"]

    def test_json_mixed_plan_executes_only_writable_sources(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Manual rows stay visible while writable rows execute normally."""
        self._seed_config(config, ["cursor-tool", "managed-tool"])
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "cursor-tool", "Cursor (user)", entry={"transport": "stdio", "command": "npx"}
                ),
                _cand(
                    "managed-tool",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["planned"] == [{"name": "managed-tool", "source": "Claude Code (user)"}]
        assert [(row["name"], row["source"]) for row in data["manual"]] == [
            ("cursor-tool", "Cursor (user)")
        ]
        assert data["pruned"] == [{"name": "managed-tool", "source": "Claude Code (user)"}]
        assert data["failed"] == []
        remove_calls = [
            call for call in fake_claude["calls"] if call[:3] == ["claude", "mcp", "remove"]
        ]
        assert remove_calls == [["claude", "mcp", "remove", "managed-tool", "-s", "user"]]

    def test_json_partial_failure_carries_hint_and_exits_1(
        self, runner, config, monkeypatch, fake_claude
    ):
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [self._dual_candidate()])
        fake_claude["script"] = [_FakeClaudeResult(returncode=1, stderr="boom")]
        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        # json.loads tolerates leading whitespace, so pin byte-level purity
        # too: the failure-block separator line must not reach stdout
        # (codex #644 R1 caught exactly that leak).
        assert result.stdout.startswith("{")
        data = json.loads(result.stdout)  # stderr diagnostics must not corrupt stdout
        assert data["ok"] is False
        assert data["failed"][0]["name"] == "docs-langchain"
        assert data["failed"][0]["hint"] == "claude mcp remove docs-langchain -s user"
        # Human failure diagnostics still print to stderr in --json mode.
        assert "could not remove" in result.stderr

    def test_json_reports_a_desktop_document_too_deep_to_rewrite(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The standalone pruner reports the same writer failure as a failed
        row with exit 1 and a pure JSON stdout (#1279)."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_path.write_text(
            json.dumps(
                {_DESKTOP_MARKER: True, "mcpServers": {"docs-langchain": {"command": "npx"}}}
            ),
            encoding="utf-8",
        )
        before = desktop_path.read_bytes()
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(
            monkeypatch, [_cand("docs-langchain", "Claude Desktop", raw={"command": "npx"})]
        )
        fired = _fail_encoding_the_desktop_document(monkeypatch)

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert len(fired) == 1
        assert result.stdout.startswith("{")
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert data["pruned"] == []
        assert data["failed"] == [
            {
                "name": "docs-langchain",
                "source": "Claude Desktop",
                "error": f"{desktop_path} is nested too deeply to rewrite",
                "hint": proxy_mod._source_removal_hint("docs-langchain", "Claude Desktop"),
            }
        ]
        assert "private-canary" not in result.output
        assert desktop_path.read_bytes() == before

    def test_json_not_dual_registered_error_shape(self, runner, config, monkeypatch):
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [])
        result = runner.invoke(cli, ["prune", "ghost", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "not_dual_registered" and data["names"] == ["ghost"]

    def test_json_no_dual_registered_is_ok_with_empty_arrays(self, runner, config, monkeypatch):
        self._seed_config(config, ["docs-langchain"])
        self._stub_candidates(monkeypatch, [])
        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["planned"] == [] and data["manual"] == []
        assert data["pruned"] == [] and data["failed"] == []


# ── prune backup log + per-source pruned metadata (#475 PR2) ─────────────


def _backup_log_path(home: Path) -> Path:
    return home / ".memtomem" / "pruned_upstreams.json"


def _read_backup_log(home: Path) -> dict:
    return json.loads(_backup_log_path(home).read_text(encoding="utf-8"))


def _user_candidate(name: str = "alpha", *, secret: str = "tok_secret", duplicates: tuple = ()):
    """Discovery-shaped candidate from Claude Code (user) with verbatim raw.

    ``raw`` deliberately differs from ``entry`` (env secret + a field
    normalization drops) so verbatim-copy assertions can't pass by accident.
    """
    return _cand(
        name,
        "Claude Code (user)",
        entry={"transport": "stdio", "command": "npx", "args": ["-y", f"@{name}"]},
        raw={
            "command": "npx",
            "args": ["-y", f"@{name}"],
            "env": {"TOKEN": secret},
            "host_only_field": True,
        },
        duplicates=duplicates,
    )


class TestPruneUnderClaudeConfigDir:
    """Prune reads the Claude Code config and slot Claude Code uses (#1271).

    ``claude mcp remove -s user|local`` acts on ``$CLAUDE_CONFIG_DIR/.claude.json``
    when that is set (measured on Claude Code 2.1.316), and on the project
    entry Claude Code picks for its cwd. Discovery now reads the same file and
    slot, so the row prune validates and backs up is the one the remove
    deletes, and Claude Code rows are pruned again under an absolute
    ``CLAUDE_CONFIG_DIR`` (#1287 had made them manual-only).
    """

    _ENTRY = {"transport": "stdio", "command": "npx"}

    def _candidates(self):
        return [
            _cand("u", "Claude Code (user)", entry=self._ENTRY),
            _cand("l", "Claude Code (project)", entry=self._ENTRY),
            _cand("p", ".mcp.json (project)", entry=self._ENTRY),
        ]

    def _seed(self, config: Path, monkeypatch, names=("u", "l", "p"), stub=True) -> None:
        from memtomem_stm.cli import proxy as proxy_mod

        servers = {n: {"prefix": n, **self._ENTRY} for n in names}
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}), encoding="utf-8"
        )
        if stub:
            monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: self._candidates())

    @pytest.fixture
    def removals(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        calls: list[dict] = []

        def fake_run(cmd, timeout=5, cwd=None):
            calls.append({"cmd": list(cmd), "cwd": cwd, "env": os.environ.get("CLAUDE_CONFIG_DIR")})
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return calls

    @staticmethod
    def _removed(calls) -> set[tuple[str, str]]:
        return {
            (c["cmd"][3], c["cmd"][5]) for c in calls if c["cmd"][:3] == ["claude", "mcp", "remove"]
        }

    @staticmethod
    def _backed_up(home: Path) -> list[dict]:
        if not _backup_log_path(home).exists():
            return []
        return _read_backup_log(home)["entries"]

    @pytest.mark.parametrize("config_dir", [False, True], ids=["unset", "absolute"])
    def test_claude_rows_are_pruned(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path, config_dir
    ):
        if config_dir:
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-cfg"))
        self._seed(config, monkeypatch)

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["manual"] == []
        assert payload["failed"] == []
        assert self._removed(removals) == {("u", "user"), ("l", "local"), ("p", "project")}
        assert sorted(row["name"] for row in self._backed_up(_hermetic_home)) == ["l", "p", "u"]

    def test_import_prune_prunes_claude_rows(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-cfg"))
        self._seed(config, monkeypatch, names=())

        result = runner.invoke(
            cli,
            [
                "add",
                "--from-clients",
                "--all",
                "--prune",
                "--allow-project-configs",
                "--json",
                *_cfg_args(config),
            ],
        )

        assert result.exit_code == 0, result.output
        prune = json.loads(result.stdout)["prune"]
        assert prune["manual"] == []
        assert prune["failed"] == []
        assert self._removed(removals) == {("u", "user"), ("l", "local"), ("p", "project")}

    def test_import_note_prints_the_claude_remove_commands(
        self, runner, config, monkeypatch, removals, tmp_path
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-cfg"))
        self._seed(config, monkeypatch, names=())

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--allow-project-configs", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        lines = [line.strip() for line in result.output.splitlines()]
        for command in (
            "claude mcp remove u -s user",
            "claude mcp remove l -s local",
            "claude mcp remove p -s project",
        ):
            assert command in lines
        assert removals == []

    def test_the_backed_up_entry_is_the_one_in_the_active_file(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path
    ):
        """End to end, no discovery stub: a same-named stale entry in
        ``~/.claude.json`` is neither matched nor backed up."""
        cfg_dir = tmp_path / "claude-cfg"
        cfg_dir.mkdir()
        (cfg_dir / ".claude.json").write_text(
            json.dumps({"mcpServers": {"u": {"command": "npx", "args": ["active"]}}}),
            encoding="utf-8",
        )
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"u": {"command": "npx", "args": ["stale"]}}}),
            encoding="utf-8",
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "u": {
                            "prefix": "u",
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["active"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert self._removed(removals) == {("u", "user")}
        assert removals[0]["env"] == str(cfg_dir)
        [row] = self._backed_up(_hermetic_home)
        assert row["original"]["args"] == ["active"]

    def test_a_stale_subdirectory_slot_is_not_matched(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path
    ):
        """From ``<repo>/src`` Claude Code removes from ``projects[<repo>]``.

        A same-named entry left under ``projects[<repo>/src]`` (a slot
        Claude Code 2.1.316 neither reads nor writes) must not be what prune
        matches and backs up while the remove deletes the root slot's entry.
        """
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        root_key, sub_key = claude_key(repo), claude_key(repo / "src")
        cc = {
            "projects": {
                sub_key: {"mcpServers": {"l": {"command": "npx", "args": ["stale"]}}},
                root_key: {"mcpServers": {"l": {"command": "npx", "args": ["root"]}}},
            }
        }
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "l": {
                            "prefix": "l",
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["stale"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo / "src")

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert self._removed(removals) == set()
        assert self._backed_up(_hermetic_home) == []

    def test_the_root_slot_is_pruned_from_a_subdirectory(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path
    ):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        cc = {"projects": {claude_key(repo): {"mcpServers": {"l": {"command": "npx"}}}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "l": {
                            "prefix": "l",
                            "transport": "stdio",
                            "command": "npx",
                            "cwd": str((repo / "src").resolve()),
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.chdir(repo / "src")

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert self._removed(removals) == {("l", "local")}
        assert removals[0]["cwd"] is None  # the process cwd, from which Claude picks the slot
        [row] = self._backed_up(_hermetic_home)
        assert row["source"] == {"kind": "claude-project", "path": str((repo / "src").resolve())}

    def test_an_unknown_config_reads_no_claude_rows_and_says_so(
        self, runner, config, monkeypatch, removals, _hermetic_home
    ):
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"u": {"command": "npx"}}}), encoding="utf-8"
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative/cfg")
        self._seed(config, monkeypatch, names=("u",), stub=False)

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert (
            "Claude Code user and project servers were not read: CLAUDE_CONFIG_DIR is empty, "
            "relative, or contains '.' or '..'." in result.output
        )
        assert removals == []

    @pytest.mark.parametrize("after", ["_discover_candidates", "_prune_targets"])
    def test_a_config_that_becomes_unknown_mid_run_is_not_pruned(
        self, runner, config, monkeypatch, removals, _hermetic_home, after
    ):
        """A legacy ``.config.json`` appearing after discovery, or after the
        plan split, means ``claude mcp remove`` may act on another file: no
        backup row, no shell-out (#1271). The first is caught by the plan
        split, the second by the backstop before the backup append."""
        from memtomem_stm.cli import proxy as proxy_mod

        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"u": dict(self._ENTRY)}}), encoding="utf-8"
        )
        self._seed(config, monkeypatch, names=("u",), stub=False)
        original = getattr(proxy_mod, after)

        def run_then_change(*args, **kwargs):
            result = original(*args, **kwargs)
            (_hermetic_home / ".claude").mkdir(exist_ok=True)
            (_hermetic_home / ".claude" / ".config.json").write_text("{}", encoding="utf-8")
            return result

        monkeypatch.setattr(proxy_mod, after, run_then_change)

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        payload = json.loads(result.stdout)
        refused = payload["manual"] if after == "_discover_candidates" else payload["failed"]
        assert [row["name"] for row in refused] == ["u"]
        assert payload["pruned"] == []
        assert removals == []
        assert self._backed_up(_hermetic_home) == []

    @pytest.mark.parametrize("has_projects", [True, False])
    def test_an_unknown_project_slot_says_so_when_projects_exist(
        self, runner, config, monkeypatch, removals, _hermetic_home, tmp_path, has_projects
    ):
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        cc: dict = {"mcpServers": {}}
        if has_projects:
            cc["projects"] = {"/somewhere": {"mcpServers": {}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        self._seed(config, monkeypatch, names=("u",), stub=False)
        monkeypatch.chdir(wt)

        result = runner.invoke(cli, ["prune", "--all", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        note = "Note: Claude Code project servers were not read: STM cannot tell which project"
        assert (note in result.stderr) is has_projects
        assert "user and project servers were not read" not in result.stderr
        json.loads(result.stdout)

    @pytest.mark.parametrize("tty", [True, False])
    @pytest.mark.parametrize("yes", [True, False])
    def test_an_all_manual_prune_asks_nothing_and_exits_0(
        self, runner, config, monkeypatch, removals, _hermetic_home, tty, yes
    ):
        """No planned row means no consent to ask for: neither a prompt nor
        the no-TTY ``--yes`` exit (#1287; Cursor rows are the manual ones)."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: tty)
        self._seed(config, monkeypatch, names=("c",), stub=False)
        monkeypatch.setattr(
            proxy_mod,
            "_discover_candidates",
            lambda _cwd: [_cand("c", "Cursor (user)", entry=self._ENTRY)],
        )

        args = ["prune", "--all", *(["--yes"] if yes else []), *_cfg_args(config)]
        result = runner.invoke(cli, args)

        assert result.exit_code == 0, result.output
        assert "Remove from source(s)?" not in result.output
        assert "pass --yes" not in result.output
        assert "Nothing to remove automatically" in result.output
        assert removals == []
        assert self._backed_up(_hermetic_home) == []

    def test_an_all_manual_json_prune_still_requires_yes(
        self, runner, config, monkeypatch, removals
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed(config, monkeypatch, names=("c",), stub=False)
        monkeypatch.setattr(
            proxy_mod,
            "_discover_candidates",
            lambda _cwd: [_cand("c", "Cursor (user)", entry=self._ENTRY)],
        )

        result = runner.invoke(cli, ["prune", "--all", "--json", *_cfg_args(config)])

        assert result.exit_code == 2, result.output
        assert json.loads(result.stdout)["error"] == "confirmation_required"
        assert removals == []


class TestPruneMarkingBySlot:
    """Prune marks the provenance row of the slot it removed from (#1271)."""

    @staticmethod
    def _mark(row_path: str, ref_path: str, kind: str = "claude-project") -> bool:
        from memtomem_stm.cli.proxy import _mark_pruned_sources

        label = {"claude-project": "Claude Code (project)", "mcp-json": ".mcp.json (project)"}[
            kind
        ]
        servers = {"h": {"origin": {"source": {"kind": kind, "path": row_path}}}}
        cand = _cand("h", label, entry={"command": "npx"}, source_ref={"kind": kind, "path": ref_path})
        changed = _mark_pruned_sources(servers, [cand], [("h", label)], "2026-11-01T00:00:00Z")
        return changed and servers["h"]["origin"]["source"].get("pruned") is True

    def test_a_root_record_pruned_from_a_subdirectory_is_marked(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()

        assert self._mark(str(repo.resolve()), str((repo / "sub").resolve())) is True

    def test_another_repository_is_not_marked(self, tmp_path):
        for name in ("a", "b"):
            (tmp_path / name / ".git").mkdir(parents=True)

        assert self._mark(str(tmp_path / "a"), str(tmp_path / "b")) is False

    def test_an_unknown_slot_is_not_marked(self, tmp_path):
        wt = tmp_path / "wt"
        (wt / "sub").mkdir(parents=True)
        (wt / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")

        assert self._mark(str(wt), str(wt / "sub")) is False

    def test_other_kinds_keep_exact_path_equality(self, tmp_path):
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "sub").mkdir()

        assert (
            self._mark(str(repo / ".mcp.json"), str(repo / "sub" / ".mcp.json"), kind="mcp-json")
            is False
        )
        assert self._mark(str(repo / ".mcp.json"), str(repo / ".mcp.json"), kind="mcp-json")


class TestEnvDivergentPrune:
    """The #983 reproduction, against real client-config files: one client,
    one upstream, no duplicates. Same command line, different ``env`` — a
    different database, tenant or token — and `mms prune` deleted the host
    entry that held the only copy of that configuration."""

    def _setup_home(self, tmp_path: Path, monkeypatch):
        home = tmp_path / "env-home"
        home.mkdir()
        cwd = tmp_path / "env-cwd"
        cwd.mkdir()
        set_home(monkeypatch, home)
        monkeypatch.chdir(cwd)
        return home, cwd

    def _write_client(self, home: Path, env: dict) -> Path:
        path = home / ".claude.json"
        path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs": {"command": "npx", "args": ["-y", "@me/docs"], "env": env}
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        return path

    def _seed_config(self, config: Path, env: dict) -> None:
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "docs": {
                            "prefix": "docs",
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["-y", "@me/docs"],
                            "env": env,
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_named_prune_refuses_and_says_why(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        home, _cwd = self._setup_home(tmp_path, monkeypatch)
        client = self._write_client(home, {"DB": "prod"})
        before = client.read_text(encoding="utf-8")
        self._seed_config(config, {"DB": "staging"})

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "not dual-registered: docs" in result.output
        assert "`env`" in result.output
        assert fake_claude["calls"] == []
        assert client.read_text(encoding="utf-8") == before

    def test_prune_all_removes_nothing(self, runner, config, tmp_path, monkeypatch, fake_claude):
        home, _cwd = self._setup_home(tmp_path, monkeypatch)
        client = self._write_client(home, {"DB": "prod"})
        before = client.read_text(encoding="utf-8")
        self._seed_config(config, {"DB": "staging"})

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "No dual-registered upstreams found" in result.output
        assert fake_claude["calls"] == []
        assert client.read_text(encoding="utf-8") == before

    def test_the_same_env_still_prunes(self, runner, config, tmp_path, monkeypatch, fake_claude):
        """Positive control on the same fixtures: without the divergence this
        is an ordinary dual registration and prune collapses it."""
        home, _cwd = self._setup_home(tmp_path, monkeypatch)
        self._write_client(home, {"DB": "prod"})
        self._seed_config(config, {"DB": "prod"})

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert [(c[3], c[5]) for c in argvs] == [("docs", "user")]


class TestUnreadableHostIdentityPrune:
    """The mirror of #983's registered-side refusal, on the host operand
    (#984). ``_normalize_client_entry`` takes ``env`` / ``headers`` only when
    they are already mappings, so a host entry carrying ``"env": ["DB=prod"]``
    normalizes to a candidate with no env at all; against an STM upstream that
    holds none either, identity said "same server" and `mms prune` deleted the
    host entry that held the only live copy of that block.

    Real client-config files, not stubbed candidates: the erasure happens
    inside ``_normalize_client_entry``, so a stub would assert the fixture
    rather than the fix.
    """

    def _setup_home(self, tmp_path: Path, monkeypatch):
        home = tmp_path / "unreadable-home"
        home.mkdir()
        cwd = tmp_path / "unreadable-cwd"
        cwd.mkdir()
        set_home(monkeypatch, home)
        monkeypatch.chdir(cwd)
        desktop = home / "Library/Application Support/Claude"
        desktop.mkdir(parents=True)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod,
            "_desktop_config_path",
            lambda: desktop / "claude_desktop_config.json",
        )
        return home, cwd, desktop

    def _write_client(self, home: Path, entry: dict) -> Path:
        path = home / ".claude.json"
        path.write_text(json.dumps({"mcpServers": {"docs": entry}}, indent=2), encoding="utf-8")
        return path

    def _seed_config(self, config: Path, server: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"docs": server}}, indent=2),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_named_prune_refuses_a_non_mapping_env(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The issue's reproduction. One client, one upstream, same command,
        and the host entry states an ``env`` this build cannot read."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        client = self._write_client(
            home, {"command": "npx", "args": ["-y", "@me/docs"], "env": ["DB=prod"]}
        )
        before = client.read_text(encoding="utf-8")
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "not dual-registered: docs" in result.output
        assert fake_claude["calls"] == []
        assert client.read_text(encoding="utf-8") == before
        assert not (home / ".memtomem" / "pruned_upstreams.json").exists()

    def test_named_prune_refuses_a_non_mapping_headers(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The same on the HTTP side. ``headers`` joined identity in the same
        change ``env`` did, and an HTTP entry has no checkout to fall back on,
        so this is the only unreadable-identity state it has."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        client = self._write_client(
            home,
            {"type": "http", "url": "https://docs.example/mcp", "headers": ["Authorization: t"]},
        )
        before = client.read_text(encoding="utf-8")
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "streamable_http", "url": "https://docs.example/mcp"},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "not dual-registered: docs" in result.output
        assert fake_claude["calls"] == []
        assert client.read_text(encoding="utf-8") == before

    def test_a_readable_host_entry_still_prunes(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """Positive control on the same fixtures: with the block spelled as a
        mapping this is an ordinary dual registration and prune collapses it,
        so the refusals above are the unreadable block and not the shape of
        this setup."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(
            home, {"command": "npx", "args": ["-y", "@me/docs"], "env": {"DB": "prod"}}
        )
        self._seed_config(
            config,
            {
                "prefix": "docs",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@me/docs"],
                "env": {"DB": "prod"},
            },
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        removals = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert removals == [["claude", "mcp", "remove", "docs", "-s", "user"]]

    def test_discovery_names_the_unreadable_block_without_echoing_it(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The normalizer drops the block in silence, so the refusal would be
        the operator's only clue that their config is malformed. Name the
        field and the source; never the value — an env block is where a host
        entry keeps its secrets."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(
            home,
            {"command": "npx", "args": ["-y", "@me/docs"], "env": ["DB=pw-DO-NOT-PRINT"]},
        )
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert "its env block is not a mapping" in result.output
        assert "Claude Code (user)" in result.output
        assert "DO-NOT-PRINT" not in result.output

    def test_init_does_not_offer_an_entry_it_cannot_read(
        self, runner, tmp_path, monkeypatch, fake_claude
    ):
        """The third door onto the same erasure. `mms init` compares nothing
        — the config it writes is new — but it imports the stripped entry and
        then offers to delete the host entry that holds the block, so the
        candidate is withheld from the selection there too."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(home, {"command": "npx", "args": ["-y", "@me/docs"], "env": ["DB=prod"]})
        fresh = tmp_path / "fresh_stm_proxy.json"

        result = runner.invoke(cli, ["init", "--no-validate", *_cfg_args(fresh)], input="\n")

        # No discovery list at all: 'docs' was the only entry in the only
        # client config, so init falls through to the manual prompt.
        assert "MCP server(s) in existing client configs" not in result.output
        assert "is not a mapping" in result.output
        written = json.loads(fresh.read_text(encoding="utf-8")) if fresh.exists() else {}
        assert "docs" not in written.get("upstream_servers", {})

    def test_import_declines_instead_of_calling_it_a_duplicate(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The import direction of the same erasure: the candidate compared
        equal to a no-env upstream and was skipped as `duplicate_signature`,
        a claim nothing established. It is declined with the reason the
        registered side already uses for an identity it cannot read."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs-alias": {
                            "command": "npx",
                            "args": ["-y", "@me/docs"],
                            "env": ["DB=prod"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(
            cli, ["add", "--from-clients", "--all", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["imported"] == []
        assert payload["skipped"] == [{"name": "docs-alias", "reason": "ambiguous_identity"}]

    def test_an_inert_block_on_the_other_transport_still_prunes(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The gate must not refuse what the comparator accepts. A stdio
        entry's ``headers`` is inert — no signature carries it, and
        ``_same_server`` calls such a pair the same server — so refusing on
        it declined a prune over a difference nothing else in the CLI reads
        (codex R2)."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(
            home, {"command": "npx", "args": ["-y", "@me/docs"], "headers": ["X: 1"]}
        )
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        removals = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert removals == [["claude", "mcp", "remove", "docs", "-s", "user"]]
        assert "block is not a mapping" not in result.output

    def test_an_inert_env_on_an_http_entry_still_prunes(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The mirror on the other transport: an HTTP entry's ``env`` is the
        inert one."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(
            home,
            {"type": "http", "url": "https://docs.example/mcp", "env": ["DB=prod"]},
        )
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "streamable_http", "url": "https://docs.example/mcp"},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        removals = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert removals == [["claude", "mcp", "remove", "docs", "-s", "user"]]

    def test_a_registered_entry_is_read_the_same_way(self):
        """Both operands read one rule, so the registered side gains the same
        split: an upstream carrying an inert broken block stays comparable,
        while the applicable one still makes it unreadable."""
        from memtomem_stm.cli.proxy import _stm_identity_entry

        stdio_inert = {"transport": "stdio", "command": "npx", "headers": ["X: 1"]}
        stdio_broken = {"transport": "stdio", "command": "npx", "env": ["DB=prod"]}
        http_inert = {"transport": "streamable_http", "url": "https://x/mcp", "env": ["DB=prod"]}
        assert _stm_identity_entry(stdio_inert) is not None
        assert _stm_identity_entry(stdio_broken) is None
        assert _stm_identity_entry(http_inert) is not None

    def test_one_entry_scanned_twice_warns_once(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """Run from ``$HOME`` and ``~/.cursor/mcp.json`` is both the user and
        the project Cursor source, so discovery reads one physical entry
        twice. Two notes read as two broken entries."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        monkeypatch.chdir(home)
        cursor = home / ".cursor"
        cursor.mkdir()
        (cursor / "mcp.json").write_text(
            json.dumps(
                {"mcpServers": {"docs": {"command": "npx", "env": ["DB=prod"]}}},
                indent=2,
            ),
            encoding="utf-8",
        )
        self._seed_config(config, {"prefix": "docs", "transport": "stdio", "command": "npx"})

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.output.count("block is not a mapping") == 1

    def test_two_clients_holding_identical_broken_entries_each_get_a_note(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The dedup must not buy silence. Two clients can hold the same
        broken entry, and suppressing the second source's note is the same
        silence the note exists to break — the first version keyed on the
        entry's content and did exactly that (codex R3)."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        broken = {"command": "npx", "args": ["-y", "@me/docs"], "env": ["DB=prod"]}
        self._write_client(home, dict(broken))
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps({"mcpServers": {"docs": dict(broken)}}, indent=2), encoding="utf-8"
        )
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.output.count("block is not a mapping") == 2
        assert "Claude Code (user)" in result.output
        assert "Claude Desktop" in result.output

    def test_two_paths_aliased_to_one_config_warn_once(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The locator is the file itself, not the string a client is
        configured with. Claude Code's path was compared unresolved while
        Cursor's was resolved, so symlinking one client's config to another's
        warned twice for one entry (codex R4)."""
        home, _cwd, _desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(home, {"command": "npx", "args": ["-y", "@me/docs"], "env": ["DB=prod"]})
        cursor = home / ".cursor"
        cursor.mkdir()
        try:
            (cursor / "mcp.json").symlink_to(home / ".claude.json")
        except OSError as exc:  # pragma: no cover - platform privilege
            pytest.skip(f"symlinks unavailable: {exc}")
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "docs", "--yes", *_cfg_args(config)])

        assert result.output.count("block is not a mapping") == 1

    def test_a_same_name_entry_with_an_unreadable_block_is_a_conflict(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """Discovery's dedup reads the same erased entries. Two sources whose
        *normalized* entries are identical are one server only if both were
        readable — folding them together puts the second file on the prune
        list of an entry whose identity was never established, which is the
        back door #981 closed for a different reason."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_client(home, {"command": "npx", "args": ["-y", "@me/docs"]})
        desktop_config = desktop / "claude_desktop_config.json"
        desktop_config.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs": {
                            "command": "npx",
                            "args": ["-y", "@me/docs"],
                            "env": ["DB=prod"],
                        }
                    }
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        before = desktop_config.read_bytes()
        self._seed_config(
            config,
            {"prefix": "docs", "transport": "stdio", "command": "npx", "args": ["-y", "@me/docs"]},
        )

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        removals = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert removals == [["claude", "mcp", "remove", "docs", "-s", "user"]]
        # Claude Desktop is the direct-edit writer: a miss here rewrites the
        # user's file, and the erased block is what made the two look alike.
        assert desktop_config.read_bytes() == before
        log = json.loads((home / ".memtomem" / "pruned_upstreams.json").read_text(encoding="utf-8"))
        assert [row["source"]["kind"] for row in log["entries"]] == ["claude-user"]


class TestPruneSameNameConflicts:
    """A source client can register a *different* server under a name STM
    already proxies. Discovery used to record it as a duplicate on the name
    alone, and every prune surface acts on ``[source, *duplicate_in]``, so
    `mms prune` deleted that unrelated entry (#981).

    These run against real client-config files rather than stubbed candidates:
    the classification happens inside ``_discover_candidates``, so a stub
    would assert the fixture rather than the fix.
    """

    def _setup_home(self, tmp_path: Path, monkeypatch):
        home = tmp_path / "conflict-home"
        home.mkdir()
        cwd = tmp_path / "conflict-cwd"
        cwd.mkdir()
        set_home(monkeypatch, home)
        monkeypatch.chdir(cwd)
        desktop = home / "Library/Application Support/Claude"
        desktop.mkdir(parents=True)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod,
            "_desktop_config_path",
            lambda: desktop / "claude_desktop_config.json",
        )
        return home, cwd, desktop

    def _write_sources(self, home: Path, desktop: Path) -> Path:
        """User scope registers the server STM proxies; Claude Desktop
        registers something else entirely under the same name."""
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"docs": {"command": "npx", "args": ["-y", "@me/docs"]}}}),
            encoding="utf-8",
        )
        desktop_config = desktop / "claude_desktop_config.json"
        desktop_config.write_text(
            json.dumps(
                {"mcpServers": {"docs": {"command": "python", "args": ["-m", "unrelated"]}}},
                indent=2,
            ),
            encoding="utf-8",
        )
        return desktop_config

    def _seed_config(self, config: Path) -> None:
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "docs": {
                            "prefix": "docs",
                            "transport": "stdio",
                            "command": "npx",
                            "args": ["-y", "@me/docs"],
                        }
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_prune_leaves_the_conflicting_source_untouched(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The matching source is pruned; the divergent one keeps its entry,
        gets no backup row, and is named to the operator. Claude Desktop is
        the direct-edit writer, so a miss here rewrites the user's file."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        desktop_config = self._write_sources(home, desktop)
        before = desktop_config.read_bytes()
        self._seed_config(config)

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        removals = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert removals == [["claude", "mcp", "remove", "docs", "-s", "user"]]
        # The one writer that edits a config file in place never ran.
        assert desktop_config.read_bytes() == before
        assert "Claude Desktop" in result.output
        assert "is a different server" in result.output

        # Backup-before-delete captured the pruned source only. A row for the
        # conflict would shadow it as the newest entry for this name and point
        # `mms eject` at a target it does not accept.
        log = json.loads((home / ".memtomem" / "pruned_upstreams.json").read_text(encoding="utf-8"))
        assert [row["source"]["kind"] for row in log["entries"]] == ["claude-user"]

    def test_prune_json_reports_the_conflict_outside_the_plan(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """`conflicts` is its own key: a script branching on `planned`,
        `manual` or `failed` must not find a row it is meant to leave alone."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_sources(home, desktop)
        self._seed_config(config)

        result = runner.invoke(cli, ["prune", "--all", "--dry-run", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["planned"] == [{"name": "docs", "source": "Claude Code (user)"}]
        assert data["conflicts"] == [{"name": "docs", "source": "Claude Desktop"}]
        assert data["manual"] == []
        assert data["failed"] == []
        assert data["ok"] is True

    def test_the_conflict_note_does_not_echo_the_other_servers_command_line(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The conflict row is the one line describing a server the operator
        did not ask to act on, and a host command line carries credentials in
        `--api-key=` arguments and URL userinfo. Naming the source is the
        whole message; echoing what it runs is a disclosure the losing entry
        never made before, when it contributed only a label (codex R1).

        The argument assertion is the one that was red: the detail line this
        replaces rendered the stdio command and its args. The `env` value is
        defense in depth — that formatter never emitted `env`, so this case
        would have passed against the old code, and it is here to fail if a
        future detail line grows one (codex R2)."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        (home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"docs": {"command": "npx", "args": ["-y", "@me/docs"]}}}),
            encoding="utf-8",
        )
        (desktop / "claude_desktop_config.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "docs": {
                            "command": "python",
                            "args": ["-m", "other", "--api-key=sk-live-DO-NOT-PRINT"],
                            "env": {"DATABASE_URL": "postgres://u:pw-DO-NOT-PRINT@h/db"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(config)

        result = runner.invoke(cli, ["prune", "--all", "--dry-run", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "Claude Desktop" in result.output
        assert "is a different server" in result.output
        assert "DO-NOT-PRINT" not in result.output
        assert "--api-key" not in result.output
        assert "postgres://" not in result.output

    def test_import_prune_neither_writes_nor_records_the_conflict(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """`add --from-clients --prune` must not carry the conflict into
        `origin.duplicates` either.

        Not because a persisted row would be deleted later -- a later prune
        rediscovers live candidates, and eject reads the duplicates only for
        its report -- but because that block is the entry's provenance. A
        conflict row sits there permanently at ``pruned: false``, so
        ``_origin_fully_pruned`` never turns true and ``mms list`` withholds
        the "host original pruned" marker for an upstream whose own sources
        are all gone (codex R1)."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        desktop_config = self._write_sources(home, desktop)
        before = desktop_config.read_bytes()
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--all", "--prune", "--json", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["prune"]["pruned"] == [{"name": "docs", "source": "Claude Code (user)"}]
        assert payload["prune"]["conflicts"] == [{"name": "docs", "source": "Claude Desktop"}]
        assert payload["prune"]["failed"] == []
        assert desktop_config.read_bytes() == before

        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["docs"]["origin"]
        assert origin["source"]["kind"] == "claude-user"
        assert origin.get("duplicates", []) == []

    def test_the_hint_only_path_names_the_conflict_without_recommending_an_edit(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """Without `--prune` the run prints removal hints. The conflict gets a
        note instead of a hint: telling the operator to delete that entry is
        the same clobber, moved into a copy-paste line."""
        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_sources(home, desktop)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(cli, ["add", "--from-clients", "--all", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "claude mcp remove docs -s user" in result.output
        assert "is a different server" in result.output
        # No edit is recommended for the desktop entry, by hint or by name.
        assert "claude_desktop_config" not in result.output
        assert result.output.count("claude mcp remove") == 1

    def test_the_import_preview_marks_the_divergent_source(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The preview line is where the operator learns a name is contested,
        and it is the only place that note fits — the picker renders its own
        titles. Calling that source "also in" told them the opposite about
        their own configs."""
        from memtomem_stm.cli import proxy as proxy_mod

        home, _cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_sources(home, desktop)
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda _cands: [])

        result = runner.invoke(cli, ["add", "--from-clients", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "a different server in: Claude Desktop" in result.output
        assert "also in:" not in result.output

    def test_the_preview_can_carry_both_notes_at_once(
        self, runner, config, tmp_path, monkeypatch, fake_claude
    ):
        """The two states are per source, so one name can be genuinely
        dual-registered and shadowed by an unrelated server at the same time.
        Rendering only the first note would hide whichever came second."""
        from memtomem_stm.cli import proxy as proxy_mod

        home, cwd, desktop = self._setup_home(tmp_path, monkeypatch)
        self._write_sources(home, desktop)
        (cwd / ".cursor").mkdir()
        (cwd / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"docs": {"command": "npx", "args": ["-y", "@me/docs"]}}}),
            encoding="utf-8",
        )
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda _cands: [])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--allow-project-configs", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert "also in: Cursor (project)" in result.output
        assert "a different server in: Claude Desktop" in result.output


class TestPruneBackupLog:
    """Every prune path appends the verbatim host entry to
    ``~/.memtomem/pruned_upstreams.json`` BEFORE the host delete runs
    (#475 PR2). The log is the only recovery source for entries without an
    ``origin`` block, so backup-before-delete is the load-bearing order and
    a failed append must skip the delete."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_import_prune_appends_verbatim_row_per_source(
        self, runner, config, monkeypatch, fake_claude, _hermetic_home
    ):
        """`add --import --prune` writes one row per pruned source — primary
        and duplicate each with their OWN verbatim raw — at 0600."""
        import stat as stat_mod

        cand = _user_candidate(
            "github",
            duplicates=(
                _cand(
                    "github",
                    "Claude Code (project)",
                    raw={"command": "npx", "args": ["-y", "@github"], "type": "stdio"},
                    source_ref={"kind": "claude-project", "path": "/proj"},
                ),
            ),
        )
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        log_path = _backup_log_path(_hermetic_home)
        if sys.platform != "win32":  # chmod is a near-no-op on Windows
            assert stat_mod.S_IMODE(log_path.stat().st_mode) == 0o600
        log = _read_backup_log(_hermetic_home)
        assert log["schema_version"] == 1
        assert [(r["name"], r["source"], r["original"]) for r in log["entries"]] == [
            ("github", {"kind": "claude-user"}, cand.raw),
            (
                "github",
                {"kind": "claude-project", "path": "/proj"},
                cand.duplicates[0].raw,
            ),
        ]
        assert all(r["pruned_at"] for r in log["entries"])

    def test_backup_log_accumulates_across_runs(
        self, runner, config, monkeypatch, fake_claude, _hermetic_home
    ):
        """Append-only: a second prune run adds rows, never rewrites."""
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [_user_candidate("one")])
        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        self._stub_candidates(monkeypatch, [_user_candidate("two")])
        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        log = _read_backup_log(_hermetic_home)
        assert [r["name"] for r in log["entries"]] == ["one", "two"]

    def test_crash_between_append_and_delete_keeps_row_and_host_entry(
        self, runner, config, tmp_path, monkeypatch, _hermetic_home
    ):
        """Backup-before-delete pin (RFC acceptance): crash AFTER the append
        but BEFORE the host delete → the backup row exists and the host file
        still holds the entry. The reverse order would leave neither."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_entry = {"command": "npx", "args": ["-y", "@d"], "env": {"K": "v"}}
        desktop_path.write_text(
            json.dumps({"mcpServers": {"crashy": desktop_entry}}, indent=2),
            encoding="utf-8",
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        cand = _cand(
            "crashy",
            "Claude Desktop",
            entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
            raw=dict(desktop_entry),
            source_ref={"kind": "claude-desktop"},
        )
        self._seed_config(config, {"crashy": {"prefix": "cr", **cand.entry}})
        self._stub_candidates(monkeypatch, [cand])

        def boom(name, source, expected):
            raise RuntimeError("simulated crash between backup append and host delete")

        monkeypatch.setattr(proxy_mod, "_prune_from_source", boom)

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert isinstance(result.exception, RuntimeError)

        # Row landed before the crash...
        log = _read_backup_log(_hermetic_home)
        assert [(r["name"], r["original"]) for r in log["entries"]] == [("crashy", desktop_entry)]
        # ...and the host entry survived untouched.
        host = json.loads(desktop_path.read_text(encoding="utf-8"))
        assert host["mcpServers"]["crashy"] == desktop_entry

    def test_a_desktop_entry_edited_during_the_prompt_is_not_deleted(
        self, runner, config, tmp_path, monkeypatch, _hermetic_home
    ):
        """The entry was backed up as read, then deleted by name, so an edit
        made while the prompt was open was lost with a backup row for the
        older entry, and the run reported success (#1900)."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        read_entry = {"command": "/bin/echo", "timeout": 30}
        edited_entry = {"command": "/bin/other", "timeout": 99}
        desktop_path.write_text(json.dumps({"mcpServers": {"srv": read_entry}}), encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)
        cand = _cand(
            "srv",
            "Claude Desktop",
            entry={"transport": "stdio", "command": "/bin/echo"},
            raw=dict(read_entry),
            source_ref={"kind": "claude-desktop"},
        )
        self._seed_config(config, {"srv": {"prefix": "srv", **cand.entry}})
        self._stub_candidates(monkeypatch, [cand])
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)

        def edit_then_confirm(*_args, **_kwargs):
            desktop_path.write_text(
                json.dumps({"mcpServers": {"srv": edited_entry}}), encoding="utf-8"
            )
            return True

        monkeypatch.setattr(proxy_mod.click, "confirm", edit_then_confirm)

        result = runner.invoke(cli, ["prune", "srv", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "changed after STM read it, so it was left in place" in result.output
        # The manual step printed under the failure removes the edited entry,
        # which the backup row does not hold, so the failure says so first.
        caution = "keep a copy of this one if you remove it by hand"
        manual = "To remove them manually:"
        assert caution in result.output and manual in result.output
        assert result.output.index(caution) < result.output.index(manual)
        host = json.loads(desktop_path.read_text(encoding="utf-8"))
        assert host["mcpServers"] == {"srv": edited_entry}
        # The row appended before the delete stays, as after a crash there.
        log = _read_backup_log(_hermetic_home)
        assert [(r["name"], r["original"]) for r in log["entries"]] == [("srv", read_entry)]
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert "origin" not in saved["upstream_servers"]["srv"]

    def test_the_json_failure_of_a_changed_desktop_entry_carries_the_caution(
        self, runner, config, tmp_path, monkeypatch, _hermetic_home
    ):
        """``--json`` pairs the failure with the manual removal step as its
        ``hint``, so the ``error`` beside it has to say the entry that step
        removes has no backup."""
        from memtomem_stm.cli import proxy as proxy_mod

        desktop_path = tmp_path / "claude_desktop_config.json"
        read_entry = {"command": "/bin/echo", "timeout": 30}
        edited_entry = {"command": "/bin/other", "timeout": 99}
        desktop_path.write_text(
            json.dumps({"mcpServers": {"srv": edited_entry}}), encoding="utf-8"
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)
        cand = _cand(
            "srv",
            "Claude Desktop",
            entry={"transport": "stdio", "command": "/bin/echo"},
            raw=dict(read_entry),
            source_ref={"kind": "claude-desktop"},
        )
        self._seed_config(config, {"srv": {"prefix": "srv", **cand.entry}})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(cli, ["prune", "srv", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        (row,) = json.loads(result.stdout)["failed"]
        assert row["name"] == "srv"
        assert "keep a copy of this one if you remove it by hand" in row["error"]
        assert row["hint"] == f"# Edit {desktop_path} and remove 'srv' under mcpServers."
        host = json.loads(desktop_path.read_text(encoding="utf-8"))
        assert host["mcpServers"] == {"srv": edited_entry}

    def test_failed_delete_leaves_stale_row_and_pruned_false(
        self, runner, config, monkeypatch, fake_claude, _hermetic_home
    ):
        """A failed host delete leaves the already-appended row in place
        (stale, harmless — the log is advisory) and must NOT flip the
        origin row's ``pruned`` flag."""
        cand = _user_candidate("flaky")
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [cand])
        fake_claude["script"] = [_FakeClaudeResult(returncode=1, stderr="nope")]

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        log = _read_backup_log(_hermetic_home)
        assert [r["name"] for r in log["entries"]] == ["flaky"]

        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["flaky"]["origin"]
        assert origin["source"]["pruned"] is False
        assert "pruned_at" not in origin["source"]

    def test_corrupt_backup_log_refuses_append_and_skips_delete(
        self, runner, config, tmp_path, monkeypatch, _hermetic_home
    ):
        """A corrupt log is never clobbered (it's the last-resort recovery
        source) — the append fails, and the host delete is SKIPPED so the
        original keeps existing somewhere."""
        from memtomem_stm.cli import proxy as proxy_mod

        log_path = _backup_log_path(_hermetic_home)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("{not json", encoding="utf-8")

        desktop_path = tmp_path / "claude_desktop_config.json"
        desktop_entry = {"command": "npx", "args": ["-y", "@d"]}
        desktop_path.write_text(
            json.dumps({"mcpServers": {"keep": desktop_entry}}), encoding="utf-8"
        )
        monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: desktop_path)

        cand = _cand(
            "keep",
            "Claude Desktop",
            entry={"transport": "stdio", "command": "npx", "args": ["-y", "@d"]},
            raw=dict(desktop_entry),
            source_ref={"kind": "claude-desktop"},
        )
        self._seed_config(config, {"keep": {"prefix": "k", **cand.entry}})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(cli, ["prune", "--all", "--yes", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "move it aside" in result.output

        # No clobber, no delete.
        assert log_path.read_text(encoding="utf-8") == "{not json"
        host = json.loads(desktop_path.read_text(encoding="utf-8"))
        assert "keep" in host["mcpServers"]


class TestPerSourcePrunedMetadata:
    """Successful prunes flip the matching ``origin`` row's per-source
    ``pruned``/``pruned_at`` (#475 PR2) — a single ``pruned`` boolean would
    misreport partial failure across primary + duplicate sources."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def test_inline_import_prune_marks_origin_source(
        self, runner, config, monkeypatch, fake_claude
    ):
        cand = _user_candidate("github")
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["github"]["origin"]
        assert origin["source"]["pruned"] is True
        assert origin["source"]["pruned_at"]
        # The verbatim restore payload must survive the metadata save.
        assert origin["original"] == cand.raw

    @pytest.mark.parametrize("bad", [5, 1.5, True, "s", {"k": "v"}])
    def test_prune_reads_duplicates_that_are_not_a_list_as_no_rows(
        self, runner, config, monkeypatch, fake_claude, bad
    ):
        """A non-zero number or ``true`` there ended ``mms prune`` in a
        ``TypeError`` with no ``--json`` document (#1898). The source row is
        still marked, and the field is saved as it was."""
        cand = _user_candidate("github")
        self._seed_config(
            config,
            {
                "github": {
                    "prefix": "gh",
                    **cand.entry,
                    "origin": {
                        "source": {"kind": "claude-user"},
                        "imported_at": "2026-06-11T00:00:00Z",
                        "duplicates": bad,
                    },
                }
            },
        )
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(cli, ["prune", "github", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["pruned"] == [{"name": "github", "source": "Claude Code (user)"}]
        assert payload["failed"] == []
        origin = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]["github"][
            "origin"
        ]
        assert origin["source"]["pruned"] is True
        assert origin["duplicates"] == bad

    def test_partial_failure_marks_only_successful_source(
        self, runner, config, monkeypatch, fake_claude
    ):
        """Primary (claude-user) succeeds, duplicate (claude-desktop, file
        missing) fails → only the primary row flips."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod, "_desktop_config_path", lambda: Path("/nonexistent/desktop.json")
        )
        cand = _user_candidate(
            "github",
            duplicates=(
                _cand(
                    "github",
                    "Claude Desktop",
                    raw={"command": "npx", "args": ["-y", "@github"]},
                ),
            ),
        )
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["github"]["origin"]
        assert origin["source"]["pruned"] is True
        assert origin["duplicates"] == [{"kind": "claude-desktop", "pruned": False}]

    def test_standalone_prune_updates_origin_and_saves(
        self, runner, config, monkeypatch, fake_claude
    ):
        """``mms prune`` (post-hoc) flips the origin row of an entry imported
        earlier, matching by structured ``(kind, path)``."""
        cand = _user_candidate("github")
        entry = {
            "prefix": "gh",
            **cand.entry,
            "origin": {
                "schema_version": 1,
                "source": {"kind": "claude-user", "pruned": False},
                "duplicates": [],
                "imported_at": "2026-06-11T00:00:00+00:00",
                "original": cand.raw,
            },
        }
        self._seed_config(config, {"github": entry})
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(cli, ["prune", "github", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["github"]["origin"]
        assert origin["source"]["pruned"] is True
        assert origin["source"]["pruned_at"]
        assert origin["original"] == cand.raw

    def test_standalone_prune_without_origin_leaves_config_untouched(
        self, runner, config, monkeypatch, fake_claude
    ):
        """No origin row to flip → no config rewrite (byte-identical)."""
        cand = _user_candidate("github")
        self._seed_config(config, {"github": {"prefix": "gh", **cand.entry}})
        before = config.read_text(encoding="utf-8")
        self._stub_candidates(monkeypatch, [cand])

        result = runner.invoke(cli, ["prune", "github", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert config.read_text(encoding="utf-8") == before

    def test_metadata_save_failure_leaves_origin_and_backup_restorable(
        self, runner, config, monkeypatch, fake_claude, _hermetic_home
    ):
        """Save-import-first order pin (RFC acceptance): the import (with
        origin, ``pruned: false``) is saved BEFORE any host delete, so a
        step-③ metadata-save failure still leaves the entry restorable —
        origin on disk + backup row appended + host delete done."""
        from memtomem_stm.cli import proxy as proxy_mod

        cand = _user_candidate("github")
        self._seed_config(config, {})
        self._stub_candidates(monkeypatch, [cand])

        real_save = proxy_mod._save
        calls = {"n": 0}

        def flaky_save(path, data):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("disk full at metadata save")
            real_save(path, data)

        monkeypatch.setattr(proxy_mod, "_save", flaky_save)

        result = runner.invoke(
            cli,
            ["add", "--from-clients", "--prune", *_cfg_args(config)],
            input="all\n\n",
        )
        assert isinstance(result.exception, OSError)
        assert calls["n"] == 2  # import save succeeded, metadata save crashed

        # Step-① save survived: origin (with verbatim original) is on disk.
        saved = json.loads(config.read_text(encoding="utf-8"))
        origin = saved["upstream_servers"]["github"]["origin"]
        assert origin["original"] == cand.raw
        assert origin["source"]["pruned"] is False
        # Step ② ran: backup row appended and host delete executed.
        log = _read_backup_log(_hermetic_home)
        assert [r["name"] for r in log["entries"]] == ["github"]
        assert ["claude", "mcp", "remove", "github", "-s", "user"] in fake_claude["calls"]


# ── mms eject (#475 PR3) ────────────────────────────────────────────────


def _eject_entry(
    *,
    kind: str = "claude-user",
    path: str | None = None,
    original: dict | None = None,
    duplicates: list[dict] | None = None,
    command: str = "npx",
    args: list[str] | None = None,
) -> dict:
    """STM config entry with an origin block, shaped like a real import."""
    if original is None:
        original = {"command": command, "args": args or ["-y", "@demo"]}
    source: dict = {"kind": kind, "pruned": True, "pruned_at": "2026-06-11T00:00:00Z"}
    if path is not None:
        source["path"] = path
    return {
        "prefix": "dm",
        "transport": "stdio",
        "command": command,
        "args": args or ["-y", "@demo"],
        "origin": {
            "schema_version": 1,
            "source": source,
            "duplicates": duplicates or [],
            "imported_at": "2026-06-11T00:00:00Z",
            "original": original,
        },
    }


class TestEjectCommand:
    """``mms eject`` restores the verbatim host entry, verifies the restore
    against the backing host config, and only then removes the STM entry
    (#475 PR3). Order invariant: host write first, STM removal second —
    every failure mode is dual registration, never disappearance."""

    def test_help_names_cursor_origins_as_requiring_a_writable_target(self, runner):
        result = runner.invoke(cli, ["eject", "--help"])

        assert result.exit_code == 0, result.output
        assert "including cursor-*" in result.output
        assert "Entries with a writable recorded origin ignore this" in result.output

    @pytest.mark.parametrize("kind", ["claude-user", "claude-project"])
    def test_manual_hint_shell_quotes_name(self, kind):
        """The manual `claude mcp add-json` fallback already quotes the payload;
        the adjacent `{name}` (an imported server name, unvalidated here) must
        be quoted too so a whitespace name stays one argv token (#741)."""
        from memtomem_stm.cli.proxy import _eject_manual_hint

        hint = _eject_manual_hint("my server", kind, "/proj dir", {"command": "npx"})
        argv = shlex.split(hint)
        # `add-json` is followed by the name as a single token, whitespace intact
        # (claude-project prefixes a `cd <path> &&`, so index by add-json, not [0]).
        assert argv[argv.index("add-json") + 1] == "my server"

    @pytest.mark.parametrize("kind", ["claude-user", "claude-project"])
    def test_manual_hint_uses_cmd_quoting_on_windows(self, kind, monkeypatch):
        """`_shell_join` renders the whitespace name and the JSON payload with
        `cmd.exe`-valid double quotes on win32 (#745). Embedded quotes in the
        payload render as `""` (not `\\"`) so cmd's quote parity holds — the
        old `\\"` form toggled cmd out of the quoted span at each inner quote
        (cmd ignores the backslash), which would expose any shell
        metacharacter in the payload to command splitting (#749). The child
        CRT reads `""` as one literal quote, so the payload round-trips. The
        `&&` in the claude-project chain stays a literal shell operator, never
        an argv token."""
        from memtomem_stm.cli.proxy import _eject_manual_hint

        monkeypatch.setattr(sys, "platform", "win32")
        hint = _eject_manual_hint("my server", kind, "/proj dir", {"command": "npx"})
        payload = 'add-json "my server" "{""command"": ""npx""}"'
        if kind == "claude-user":
            assert hint == f"claude mcp {payload} -s user"
        else:
            assert hint == f'cd "/proj dir" && claude mcp {payload} -s local'

    def test_manual_hint_compound_suppresses_injected_newline_tail(self):
        """#751 at the compound (fragment-embedding) ``cd X && <join>`` site: a
        control char in *either* leg's config-derived value fully collapses that
        leg to the diagnostic, so an injected newline-tail never survives as an
        executable token. The tainted value is replaced wholesale — the guard is
        inside ``_shell_join`` — leaving only the app-owned ``cd``/``&&`` scaffold
        (benign, documented). Pins that the injection marker is gone in both
        orientations, closing the composability concern for this site."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _eject_manual_hint

        marker = "INJECTED_evil_cmd"
        # Tainted NAME (right leg): the whole ``claude mcp add-json ...`` leg is
        # replaced, so neither the marker nor the payload survives.
        h_name = _eject_manual_hint(f"srv\n{marker}", "claude-project", "/proj", {"command": "npx"})
        assert _HINT_UNRENDERABLE in h_name
        assert marker not in h_name
        assert "add-json" not in h_name  # right leg fully suppressed
        # Tainted PATH (left leg): the ``cd`` leg is replaced by the diagnostic;
        # the injected marker is gone. The real right leg remains but is prefixed
        # by ``# ... &&`` (commented on bash, short-circuited on zsh/cmd).
        h_path = _eject_manual_hint("gh", "claude-project", f"/proj\n{marker}", {"command": "npx"})
        assert _HINT_UNRENDERABLE in h_path
        assert marker not in h_path

    def test_manual_hint_edit_branch_escapes_every_interpolation(self):
        """The ``mcp-json``/desktop branch renders a ``# Edit ...`` prose line,
        not a command, so ``_shell_join`` never guards it. Every config-derived
        interpolation is display-escaped (#754): the target path, the name and
        the payload JSON. Both JSON halves need it on top of ``json.dumps``,
        because ``ensure_ascii=False`` leaves C1 characters (here U+0085) raw
        inside string values.

        The two halves escape by different conventions, which is expected: the
        path is prose and uses ``_disp``'s uppercase ``\\u000D``, while the name
        and payload are JSON and so carry ``json.dumps``'s own lowercase
        escapes wherever it already escaped a character itself."""
        from memtomem_stm.cli.proxy import _eject_manual_hint

        hint = _eject_manual_hint(
            "bad\x1bname", "mcp-json", "/proj\rdir/.mcp.json", {"command": "np\x85x"}
        )
        assert not (set(hint) & {"\r", "\n", "\x00", "\x1b", "\x85"})
        assert "# Edit /proj\\u000Ddir/.mcp.json and add under mcpServers: " in hint
        assert '"bad\\u001bname"' in hint  # json.dumps escaped the ESC, lowercase
        assert '"np\\u0085x"' in hint  # _disp escaped the C1 json left raw

    @pytest.mark.parametrize(
        "name",
        [
            "bad\x1bname",
            'quote"name',  # used to end the JSON string early -> invalid
            # ``\b`` is a *valid* JSON escape, so this one used to parse
            # silently into a different key: a real backspace, not "\\b".
            "back\\bslash",
            # ``\s`` and ``\z`` are not JSON escapes, so these used to make
            # the fragment outright invalid rather than silently wrong.
            "back\\slash",
            "back\\zslash",
            "sep\u2028name",
            "서버 🚀",
        ],
    )
    def test_manual_hint_edit_branch_stays_valid_json(self, name):
        """The ``# Edit`` line's tail is meant to be pasted into an
        ``mcpServers`` object, so it must parse *and* reconstruct the exact
        key. Rendering the name through ``json.dumps`` rather than wrapping it
        in literal quotes is what makes that true for a name containing ``"``
        or ``\\``. Both used to break it, but differently, and the difference is
        why both are parametrized here: a ``\\`` followed by a character JSON
        does not define as an escape (``\\s``, ``\\z``) made the fragment
        outright invalid, while one JSON *does* define (``\\b``) parsed
        silently into a different key — a real backspace. ``_disp`` composes
        safely on top because ``\\uXXXX`` is itself a JSON string escape and it
        never touches backslashes."""
        from memtomem_stm.cli.proxy import _eject_manual_hint

        payload = {"command": "np\x85x", "args": ["--tag", "서버 🚀"]}
        hint = _eject_manual_hint(name, "mcp-json", "/proj/.mcp.json", payload)
        fragment = hint.split(" and add under mcpServers: ", 1)[1]
        assert json.loads("{" + fragment + "}") == {name: payload}

    def test_manual_hint_command_branches_refuse_display_hostile_values(self):
        """These branches return a command and nothing else, so there is no
        prose here to escape into — and escaping in place is not available
        anyway, since a `\\uXXXX` in a pasted `claude mcp add-json` would
        register a *different* server name. #751/#752 already collapsed the
        command to the diagnostic for CR/LF/NUL; #754 widens that same refusal
        to the rest of the display-hostile class, so an ESC or C1 in either the
        name or the payload now collapses it too."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _eject_manual_hint

        h_name = _eject_manual_hint("srv\x1b[31m", "claude-user", None, {"command": "npx"})
        assert h_name == _HINT_UNRENDERABLE
        h_payload = _eject_manual_hint("gh", "claude-user", None, {"command": "np\x85x"})
        assert h_payload == _HINT_UNRENDERABLE
        assert "\x1b" not in h_name and "\x85" not in h_payload

    def _seed_config(self, config: Path, servers: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": servers}, indent=2),
            encoding="utf-8",
        )

    def _stm_servers(self, config: Path) -> dict:
        return json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]

    @pytest.fixture
    def fake_claude_host(self, monkeypatch, _hermetic_home):
        """``_run_claude_mcp`` fake that emulates the claude CLI's writes.

        ``add-json`` applies the payload to Claude Code's config file and
        ``remove`` deletes the name from it (user scope: top-level
        ``mcpServers``; local scope: ``projects[<slot>]``), so the no-clobber
        check, ``--force`` and the post-write verify all exercise a real
        re-read. Both are stated here, not derived from STM's resolver:
        ``config`` is the file (default the hermetic ``~/.claude.json``) and
        ``slot`` maps the subprocess cwd to the key Claude Code 2.1.316 writes
        (default: the cwd resolved, in the key form Claude Code writes, as
        measured outside a repository; tests inside a repository set it). ``strip_keys``
        simulates the CLI's schema-strip of unknown fields (probed on 2.1.173);
        ``write=False`` simulates a clean exit that wrote nowhere we can see
        (wrong project slot).
        """
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {
            "calls": [],
            "rc": 0,
            "stderr": "",
            "strip_keys": [],
            "write": True,
            "config": _hermetic_home / ".claude.json",
            "slot": lambda cwd: claude_key(Path(cwd)),
        }

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append({"cmd": list(cmd), "cwd": cwd})
            if state["rc"] != 0:
                return _FakeClaudeResult(returncode=state["rc"], stderr=state["stderr"])
            verb = cmd[2]
            if verb not in ("add-json", "remove") or not state["write"]:
                return _FakeClaudeResult(returncode=0)
            name = cmd[3]
            scope = cmd[cmd.index("-s") + 1]
            cc_path = state["config"]
            cc = json.loads(cc_path.read_text(encoding="utf-8")) if cc_path.exists() else {}
            if scope == "user":
                servers = cc.setdefault("mcpServers", {})
            else:
                proj = cc.setdefault("projects", {}).setdefault(state["slot"](cwd), {})
                servers = proj.setdefault("mcpServers", {})
            if verb == "add-json":
                payload = json.loads(cmd[4])
                for key in state["strip_keys"]:
                    payload.pop(key, None)
                servers[name] = payload
            else:
                servers.pop(name, None)
            cc_path.parent.mkdir(parents=True, exist_ok=True)
            cc_path.write_text(json.dumps(cc), encoding="utf-8")
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    def _claude_user_servers(self, home: Path) -> dict:
        cc = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
        return cc.get("mcpServers", {})

    # ── round trip + verify ──

    def test_mcp_json_round_trip_deep_equal(self, runner, config, tmp_path):
        """Direct-edit restore is byte-for-byte the verbatim original —
        including fields STM's normalization drops (the round-trip
        invariant the origin block exists to guarantee)."""
        target = tmp_path / "proj" / ".mcp.json"
        target.parent.mkdir()
        original = {
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "@demo"],
            "env": {"PLAIN": "1"},
            "hostOnly": True,
        }
        self._seed_config(
            config,
            {"demo": _eject_entry(kind="mcp-json", path=str(target), original=original)},
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        written = json.loads(target.read_text(encoding="utf-8"))
        assert written["mcpServers"]["demo"] == original
        assert "demo" not in self._stm_servers(config)
        # Last upstream gone → STM self-deregistration hint.
        assert "claude mcp remove memtomem-stm" in result.output

    def test_claude_user_shell_out_writes_and_removes(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        original = {"type": "stdio", "command": "npx", "args": ["-y", "@demo"]}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        add_calls = [c for c in fake_claude_host["calls"] if c["cmd"][:3][2:] == ["add-json"]]
        assert len(add_calls) == 1
        cmd = add_calls[0]["cmd"]
        assert cmd[3] == "demo"
        assert json.loads(cmd[4]) == original
        assert cmd[-2:] == ["-s", "user"]
        assert self._claude_user_servers(_hermetic_home)["demo"] == original
        assert "demo" not in self._stm_servers(config)

    def test_desktop_direct_edit_round_trip(self, runner, config, _hermetic_home):
        from memtomem_stm.mms.import_hosts import _desktop_config_path

        desktop = _desktop_config_path()
        original = {"command": "npx", "args": ["-y", "@demo"], "env": {"X": "1"}}
        self._seed_config(config, {"demo": _eject_entry(kind="claude-desktop", original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        written = json.loads(desktop.read_text(encoding="utf-8"))
        assert written["mcpServers"]["demo"] == original

    @pytest.mark.parametrize("kind", ["mcp-json", "claude-desktop"])
    def test_a_non_utf8_host_config_fails_the_entry_without_writing(
        self, runner, config, tmp_path, _hermetic_home, kind
    ):
        """The no-clobber pre-check reads an undecodable host file as absent,
        so the plan reaches the writer; the writer must refuse, not raise."""
        from memtomem_stm.mms.import_hosts import _desktop_config_path

        if kind == "mcp-json":
            target = tmp_path / "proj" / ".mcp.json"
            entry = _eject_entry(kind=kind, path=str(target), original={"command": "npx"})
        else:
            target = _desktop_config_path()
            entry = _eject_entry(kind=kind, original={"command": "npx"})
        target.parent.mkdir(parents=True, exist_ok=True)
        prefix = b'{"mcpServers": {"sk-live-eject-canary": '
        target.write_bytes(prefix + b"\xff}}")
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert isinstance(result.exception, SystemExit), result.exception
        assert f"is not valid UTF-8 (byte offset {len(prefix)})" in result.output
        assert "sk-live-eject-canary" not in result.output
        assert target.read_bytes() == prefix + b"\xff}}"
        assert "demo" in self._stm_servers(config)

    # ── schema-loss hard gate ──

    def test_schema_strip_fails_entry_and_keeps_stm(self, runner, config, fake_claude_host):
        """The claude CLI silently drops unknown fields — a clean add-json
        exit is NOT proof the verbatim contract held. Default: the entry
        stays in STM (dual registration) and eject fails loudly."""
        original = {"type": "stdio", "command": "npx", "hostOnly": True}
        self._seed_config(config, {"demo": _eject_entry(original=original)})
        fake_claude_host["strip_keys"] = ["hostOnly"]

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "demo" in self._stm_servers(config)
        assert "hostOnly (dropped)" in result.output
        assert "--accept-schema-loss" in result.output
        assert "dual registration" in result.output

    def test_accept_schema_loss_removes_with_warning(self, runner, config, fake_claude_host):
        original = {"type": "stdio", "command": "npx", "hostOnly": True}
        self._seed_config(config, {"demo": _eject_entry(original=original)})
        fake_claude_host["strip_keys"] = ["hostOnly"]

        result = runner.invoke(
            cli, ["eject", "demo", "--yes", "--accept-schema-loss", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert "demo" not in self._stm_servers(config)
        assert "schema loss" in result.output

    def test_clean_exit_but_no_visible_write_fails(self, runner, config, fake_claude_host):
        """rc=0 with the entry absent from the expected host slot is a failed
        verify — the safety net for a CLI writing somewhere unexpected. Not a
        mismatch, so ``--accept-schema-loss`` cannot release it (#1282)."""
        self._seed_config(config, {"demo": _eject_entry()})
        fake_claude_host["write"] = False

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "demo" in self._stm_servers(config)
        assert (
            "demo: cannot verify the host entry: 'demo' is not at the expected host "
            "location after the restore — the STM entry is kept" in result.stderr
        )

    # ── host-write failure / capability message ──

    def test_host_write_failure_keeps_stm_and_prints_fallback(
        self, runner, config, fake_claude_host
    ):
        self._seed_config(config, {"demo": _eject_entry()})
        fake_claude_host["rc"] = 1
        fake_claude_host["stderr"] = "unknown command add-json"

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "demo" in self._stm_servers(config)
        assert "unknown command add-json" in result.output
        assert "claude mcp add-json demo" in result.output  # manual fallback
        assert "2.1.173" in result.output  # capability-oriented hint

    # ── no-clobber guard ──

    def test_idempotent_skip_when_host_identical(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """Same signature already in the target → skip the write, proceed
        with STM removal (idempotent re-run after a crashed first eject)."""
        original = {"type": "stdio", "command": "npx", "args": ["-y", "@demo"]}
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": dict(original)}}), encoding="utf-8"
        )
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert fake_claude_host["calls"] == []  # no shell-out at all
        assert "demo" not in self._stm_servers(config)
        assert "skip write" in result.output

    def test_no_clobber_different_entry_requires_force(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": {"command": "other-server"}}}),
            encoding="utf-8",
        )
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--force" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_force_overwrites_via_remove_then_add(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": {"command": "other-server"}}}),
            encoding="utf-8",
        )
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        verbs = [c["cmd"][2] for c in fake_claude_host["calls"]]
        assert verbs == ["remove", "add-json"]
        assert "demo" not in self._stm_servers(config)

    def test_no_clobber_env_difference_requires_force(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """Same command line, different database: the target holds a server
        this entry is not, so the plan fails with the ``--force`` hint rather
        than calling it an idempotent restore and skipping the write (#983).
        The old path reached the verify instead, where the only way past was
        ``--accept-schema-loss`` — which would have released the STM entry
        over a host entry that is a different server."""
        (_hermetic_home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "demo": {
                            "command": "npx",
                            "args": ["-y", "@demo"],
                            "env": {"DB": "prod"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        original = {"command": "npx", "args": ["-y", "@demo"], "env": {"DB": "staging"}}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--force" in result.output
        assert "--accept-schema-loss" not in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

        forced = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])
        assert forced.exit_code == 0, forced.output
        # The failed run above shelled out to nothing, so these are its calls.
        assert [c["cmd"][2] for c in fake_claude_host["calls"]] == ["remove", "add-json"]
        assert "demo" not in self._stm_servers(config)

    def test_no_clobber_matching_env_is_still_an_idempotent_skip(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """Positive control for the test above: the same fixtures with one
        env restore idempotently, so the new check cannot be passing because
        every eject now errors."""
        original = {"command": "npx", "args": ["-y", "@demo"], "env": {"DB": "prod"}}
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": dict(original)}}), encoding="utf-8"
        )
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert fake_claude_host["calls"] == []
        assert "skip write" in result.output
        assert "demo" not in self._stm_servers(config)

    def test_drift_guard_warns_on_an_env_edited_after_import(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """An STM-side ``env`` edit is a real divergence from what the host
        entry holds, and the restore drops it — so it is warned about, like
        an edited args list."""
        original = {"command": "npx", "args": ["-y", "@demo"], "env": {"DB": "prod"}}
        entry = _eject_entry(original=original)
        entry["env"] = {"DB": "edited-after-import"}
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "modified after import" in result.output
        assert self._claude_user_servers(_hermetic_home)["demo"] == original

    def test_signature_none_is_never_an_idempotent_match(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """No command/url on either side → only full structural equality may
        skip; anything else aborts (R1 M1 — ``None == None`` must not pass)."""
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": {"broken": "entry"}}}), encoding="utf-8"
        )
        self._seed_config(
            config, {"demo": _eject_entry(original={"type": "stdio", "command": "npx"})}
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--force" in result.output
        assert "demo" in self._stm_servers(config)

    def test_same_signature_different_content_never_releases_stm(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        """A host entry matching by identity (command/args/env) but NOT
        structurally (a host-only field the captured original has) must not
        satisfy the verbatim-restore invariant: the write is skipped, but the
        pre-removal verify keeps the STM entry — identity ignores exactly the
        fields the original exists to preserve (codex R1 Blocker). ``env``
        joined identity in #983, so the mismatch here rests on the host-only
        key alone."""
        original = {
            "command": "npx",
            "args": ["-y", "@demo"],
            "env": {"PLAIN": "1"},
            "hostOnly": True,
        }
        (_hermetic_home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "demo": {
                            "command": "npx",
                            "args": ["-y", "@demo"],
                            "env": {"PLAIN": "1"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert fake_claude_host["calls"] == []  # write was skipped...
        assert "demo" in self._stm_servers(config)  # ...and removal blocked
        assert "existing host entry does not match" in result.output
        assert "--accept-schema-loss" in result.output

        accepted = runner.invoke(
            cli, ["eject", "demo", "--yes", "--accept-schema-loss", *_cfg_args(config)]
        )
        assert accepted.exit_code == 0, accepted.output
        assert "demo" not in self._stm_servers(config)

    def test_signature_none_deep_equal_skips(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        weird = {"weird": "shape"}
        (_hermetic_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"demo": dict(weird)}}), encoding="utf-8"
        )
        self._seed_config(config, {"demo": _eject_entry(original=weird)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert fake_claude_host["calls"] == []
        assert "demo" not in self._stm_servers(config)

    # ── JSON-value comparison: a boolean is not a number (#1796) ──

    _SIGNATURES = pytest.mark.parametrize(
        "base", [{"command": "npx"}, {}], ids=["with-command", "no-signature"]
    )
    _DIFFERENT_VALUES = pytest.mark.parametrize(
        ("captured", "live", "changed"),
        [
            (1, 2, "hostOnly"),  # control: refused under Python equality too
            (1, True, "hostOnly"),
            (True, 1, "hostOnly"),
            (0, False, "hostOnly"),
            ({"n": 1}, {"n": True}, "hostOnly.n"),
            ([1], [True], "hostOnly"),
            ([{"n": 1}], [{"n": True}], "hostOnly"),
        ],
        ids=json.dumps,
    )

    def _seed_host_only(self, config: Path, tmp_path: Path, base: dict, captured, live) -> Path:
        """A captured original and a live ``.mcp.json`` entry sharing ``base``."""
        target = tmp_path / "proj" / ".mcp.json"
        target.parent.mkdir()
        target.write_text(
            json.dumps({"mcpServers": {"demo": {**base, "hostOnly": live}}}), encoding="utf-8"
        )
        original = {**base, "hostOnly": captured}
        self._seed_config(
            config,
            {"demo": _eject_entry(kind="mcp-json", path=str(target), original=original)},
        )
        return target

    @_DIFFERENT_VALUES
    def test_a_live_value_of_another_json_type_keeps_the_stm_entry(
        self, runner, config, tmp_path, captured, live, changed
    ):
        target = self._seed_host_only(config, tmp_path, {"command": "npx"}, captured, live)
        before = target.read_bytes()

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert f"does not match the captured original ({changed} (changed))" in result.output
        assert target.read_bytes() == before
        assert "demo" in self._stm_servers(config)

    @_DIFFERENT_VALUES
    def test_accept_schema_loss_names_a_value_of_another_json_type(
        self, runner, config, tmp_path, captured, live, changed
    ):
        target = self._seed_host_only(config, tmp_path, {"command": "npx"}, captured, live)
        before = target.read_bytes()

        result = runner.invoke(
            cli, ["eject", "demo", "--yes", "--accept-schema-loss", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert f"(schema loss accepted): {changed} (changed)\n" in result.output
        assert target.read_bytes() == before
        assert "demo" not in self._stm_servers(config)

    @_DIFFERENT_VALUES
    def test_no_signature_and_a_value_of_another_json_type_needs_force(
        self, runner, config, tmp_path, captured, live, changed
    ):
        target = self._seed_host_only(config, tmp_path, {}, captured, live)
        before = target.read_bytes()

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "its identity can't be compared" in result.output
        assert target.read_bytes() == before
        assert "demo" in self._stm_servers(config)

    @_DIFFERENT_VALUES
    def test_no_signature_force_writes_the_captured_value(
        self, runner, config, tmp_path, captured, live, changed
    ):
        target = self._seed_host_only(config, tmp_path, {}, captured, live)

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        written = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["demo"]
        # Compared as text: ``==`` on the parsed values cannot tell 1 from True.
        assert json.dumps(written) == json.dumps({"hostOnly": captured})
        assert "demo" not in self._stm_servers(config)

    @_SIGNATURES
    @pytest.mark.parametrize(
        ("captured", "live"),
        [
            (1, 1),
            (True, True),
            ([{"n": 1}, False], [{"n": 1}, False]),
            (1, 1.0),
            (1.0, 1),
            ([{"n": 1}], [{"n": 1.0}]),
        ],
        ids=json.dumps,
    )
    def test_an_equal_json_value_releases_the_stm_entry_without_a_write(
        self, runner, config, tmp_path, base, captured, live
    ):
        target = self._seed_host_only(config, tmp_path, base, captured, live)
        before = target.read_bytes()

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "schema loss" not in result.output
        assert target.read_bytes() == before
        assert "demo" not in self._stm_servers(config)

    # ── secret gate (§7) ──

    def test_secret_gate_non_tty_yes_does_not_bypass(self, runner, config, fake_claude_host):
        original = {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_secret"}}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--allow-argv-secrets" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    @pytest.mark.parametrize(
        ("section", "block", "flagged"),
        [
            ("env", {"DATABASE_URL": "postgresql://app:pw@db/prod"}, "env.DATABASE_URL"),
            ("headers", {"Cookie": "sid=abc"}, "headers.Cookie"),
        ],
    )
    def test_secret_gate_sees_neutral_key_credentials(
        self, runner, config, fake_claude_host, section, block, flagged
    ):
        """#1345: a credentialed URL under ``DATABASE_URL`` and a ``Cookie``
        header would land on the ``claude mcp add-json`` argv too."""
        original = {"command": "npx", section: block}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert f"payload carries secret-classified values ({flagged})" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_secret_gate_allow_flag_proceeds(self, runner, config, fake_claude_host):
        original = {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_secret"}}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(
            cli, ["eject", "demo", "--yes", "--allow-argv-secrets", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert "demo" not in self._stm_servers(config)

    def test_secret_gate_tty_confirm_default_no(
        self, runner, config, monkeypatch, fake_claude_host
    ):
        """TTY path: declining the dedicated secret confirm fails the entry
        even after the main eject confirm was accepted."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        original = {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_secret"}}
        self._seed_config(config, {"demo": _eject_entry(original=original)})

        result = runner.invoke(cli, ["eject", "demo", *_cfg_args(config)], input="y\nn\n")

        assert result.exit_code == 1
        assert "secret gate declined" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_secret_gate_direct_edit_scope_unaffected(self, runner, config, tmp_path):
        """mcp-json/desktop restores never shell out — no argv exposure, no gate."""
        target = tmp_path / ".mcp.json"
        original = {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_secret"}}
        self._seed_config(
            config, {"demo": _eject_entry(kind="mcp-json", path=str(target), original=original)}
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["demo"] == original

    # ── claude-project cwd rule ──

    def test_claude_project_shell_out_runs_at_recorded_path(
        self, runner, config, tmp_path, fake_claude_host
    ):
        """`-s local` resolves its project slot from the process cwd, and the
        recorded path is used EXACTLY as written — a symlinked alias must not
        be resolved away (the claude CLI keyed the slot, not us)."""
        real = tmp_path / "real-proj"
        (real / ".git").mkdir(parents=True)  # keys its own project entry (#1271)
        alias = tmp_path / "alias-proj"
        alias.symlink_to(real)
        recorded = str(alias)
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=recorded)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        add = [c for c in fake_claude_host["calls"] if c["cmd"][2] == "add-json"][0]
        assert add["cwd"] == recorded  # verbatim, not str(real)
        assert add["cmd"][-2:] == ["-s", "local"]
        assert "demo" not in self._stm_servers(config)

    def test_subdirectory_record_restores_into_the_repository_slot(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home
    ):
        """A record made from ``<repo>/src`` names that directory; Claude Code
        files ``claude mcp add -s local`` run there under ``projects[<repo>]``
        (measured, 2.1.316). Verify must read that slot (#1271)."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        root_key = claude_key(repo)
        fake_claude_host["slot"] = lambda _cwd: root_key
        recorded = str((repo / "src").resolve())
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=recorded)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        add = [c for c in fake_claude_host["calls"] if c["cmd"][2] == "add-json"][0]
        assert add["cwd"] == recorded
        cc = json.loads((_hermetic_home / ".claude.json").read_text(encoding="utf-8"))
        assert set(cc["projects"]) == {root_key}
        assert "demo" not in self._stm_servers(config)

    def test_subdirectory_record_sees_a_clobber_in_the_repository_slot(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home
    ):
        """No-clobber reads the root slot: a different same-named server there
        is refused before any host call. Only the root slot holds one, so a
        pre-check reading ``projects[<repo>/src]`` would find nothing and
        proceed."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        root_key = claude_key(repo)
        fake_claude_host["slot"] = lambda _cwd: root_key
        cc = {"projects": {root_key: {"mcpServers": {"demo": {"command": "other-server"}}}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        recorded = str((repo / "src").resolve())
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=recorded)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code != 0, result.output
        assert "--force" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)
        after = json.loads((_hermetic_home / ".claude.json").read_text(encoding="utf-8"))
        assert after == cc

    def test_force_from_a_subdirectory_replaces_the_root_slot_only(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home
    ):
        """``--force`` removes and re-adds in the root slot; a stale
        ``projects[<repo>/src]`` entry under the same name is untouched."""
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        root_key, sub_key = claude_key(repo), claude_key(repo / "src")
        fake_claude_host["slot"] = lambda _cwd: root_key
        cc = {
            "projects": {
                root_key: {"mcpServers": {"demo": {"command": "other-server"}}},
                sub_key: {"mcpServers": {"demo": {"command": "stale-decoy"}}},
            }
        }
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        recorded = str((repo / "src").resolve())
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=recorded)})

        forced = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert forced.exit_code == 0, forced.output
        after = json.loads((_hermetic_home / ".claude.json").read_text(encoding="utf-8"))
        assert after["projects"][root_key]["mcpServers"]["demo"]["command"] == "npx"
        assert after["projects"][sub_key]["mcpServers"]["demo"] == {"command": "stale-decoy"}

    def test_force_refuses_when_the_config_becomes_unknown_after_the_check(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home, monkeypatch
    ):
        """A legacy ``.config.json`` appearing between the no-clobber check and
        the pre-remove makes Claude Code act on another file: nothing at the
        host may be removed (#1271)."""
        from memtomem_stm.cli import proxy as proxy_mod

        cc = {"mcpServers": {"demo": {"command": "other-server"}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-user")})
        checked = proxy_mod._host_existing_entry

        def check_then_change(*args, **kwargs):
            entry = checked(*args, **kwargs)
            (_hermetic_home / ".claude").mkdir(exist_ok=True)
            (_hermetic_home / ".claude" / ".config.json").write_text("{}", encoding="utf-8")
            return entry

        monkeypatch.setattr(proxy_mod, "_host_existing_entry", check_then_change)

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code != 0, result.output
        assert "can no longer tell which file Claude Code reads" in result.output
        assert fake_claude_host["calls"] == []
        assert json.loads((_hermetic_home / ".claude.json").read_text(encoding="utf-8")) == cc
        assert "demo" in self._stm_servers(config)

    def test_force_does_not_add_when_the_config_becomes_unknown_during_the_remove(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home, monkeypatch
    ):
        """The add is checked too, and the refusal says the pre-remove already
        happened rather than that nothing changed (#1271)."""
        from memtomem_stm.cli import proxy as proxy_mod

        cc = {"mcpServers": {"demo": {"command": "other-server"}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-user")})
        remove = proxy_mod._claude_mcp_remove

        def remove_then_change(*args, **kwargs):
            result = remove(*args, **kwargs)
            (_hermetic_home / ".claude").mkdir(exist_ok=True)
            (_hermetic_home / ".claude" / ".config.json").write_text("{}", encoding="utf-8")
            return result

        monkeypatch.setattr(proxy_mod, "_claude_mcp_remove", remove_then_change)

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code != 0, result.output
        assert "already removed 'demo' from the host and it was not added back" in result.output
        assert [c["cmd"][2] for c in fake_claude_host["calls"]] == ["remove"]
        assert "demo" in self._stm_servers(config)

    def test_claude_user_restores_into_the_config_dir_file(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home, monkeypatch
    ):
        """Under an absolute CLAUDE_CONFIG_DIR, eject restores into
        ``$CLAUDE_CONFIG_DIR/.claude.json`` and leaves ``~/.claude.json``
        alone (#1271; refused outright before)."""
        cfg_dir = tmp_path / "claude-cfg"
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg_dir))
        fake_claude_host["config"] = cfg_dir / ".claude.json"
        decoy = {"mcpServers": {"demo": {"command": "home-decoy"}}}
        (_hermetic_home / ".claude.json").write_text(json.dumps(decoy), encoding="utf-8")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-user")})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        active = json.loads((cfg_dir / ".claude.json").read_text(encoding="utf-8"))
        assert active["mcpServers"]["demo"]["command"] == "npx"
        home = json.loads((_hermetic_home / ".claude.json").read_text(encoding="utf-8"))
        assert home == decoy
        assert "demo" not in self._stm_servers(config)

    def test_worktree_record_refuses_before_any_host_call(
        self, runner, config, tmp_path, fake_claude_host
    ):
        wt = tmp_path / "wt"
        wt.mkdir()
        (wt / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=str(wt))})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code != 0, result.output
        assert "cannot tell which project entry Claude Code uses" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_force_pre_remove_runs_at_recorded_path_too(
        self, runner, config, tmp_path, fake_claude_host, _hermetic_home
    ):
        """`--force` remove-then-add: BOTH verbs need the recorded cwd —
        `claude mcp remove -s local` run from elsewhere would delete a
        same-named entry from the wrong project (codex R1 Blocker). The
        test process cwd is unrelated to the recorded path by construction."""
        proj = tmp_path / "proj"
        (proj / ".git").mkdir(parents=True)  # keys its own project entry (#1271)
        recorded = str(proj)
        cc = {
            "projects": {
                claude_key(proj): {"mcpServers": {"demo": {"command": "other-server"}}},
            }
        }
        (_hermetic_home / ".claude.json").write_text(json.dumps(cc), encoding="utf-8")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=recorded)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--force", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        by_verb = {c["cmd"][2]: c for c in fake_claude_host["calls"]}
        assert set(by_verb) == {"remove", "add-json"}
        assert by_verb["remove"]["cwd"] == recorded
        assert by_verb["add-json"]["cwd"] == recorded

    @pytest.mark.parametrize("force", [True, False])
    def test_claude_write_refuses_when_the_argv_cannot_encode(
        self, runner, config, fake_claude_host, _hermetic_home, force
    ):
        """Both claude paths pass the name and payload as subprocess
        arguments, which encode to UTF-8; a lone surrogate makes that raise
        uncaught, since the callers guard `FileNotFoundError`/`OSError`
        (#757). Parametrized because the guard first sat on the `--force`
        branch only, leaving the plain path — the common one — crashing with
        a traceback instead of the diagnostic this function returns.

        On `--force` the stake is higher still: its pre-remove is
        destructive, so raising after it would leave the host with neither
        the old registration nor the new one."""
        self._seed_config(config, {SURROGATE_NAME: _eject_entry()})
        argv = ["eject", SURROGATE_NAME, "--yes", *(["--force"] if force else [])]

        result = runner.invoke(cli, argv + _cfg_args(config))

        assert not isinstance(result.exception, UnicodeEncodeError)
        assert result.exit_code == 1
        assert "not valid UTF-8" in result.output
        assert fake_claude_host["calls"] == []  # neither verb ran
        assert SURROGATE_NAME in self._stm_servers(config)

    def test_claude_project_vanished_path_aborts_entry(self, runner, config, tmp_path):
        gone = str(tmp_path / "deleted-proj")
        self._seed_config(config, {"demo": _eject_entry(kind="claude-project", path=gone)})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "no longer exists" in result.output
        assert "--to" in result.output
        assert "demo" in self._stm_servers(config)

    # ── --to / origin-less entries ──

    def test_origin_less_requires_to(self, runner, config):
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})

        result = runner.invoke(cli, ["eject", "plain", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "STM cannot infer the original host" in result.output
        assert "--to TARGET" in result.output
        assert "claude-project[:PATH]" in result.output
        assert "This STM entry was not changed" in result.output

    def test_origin_less_suggests_backup_log_row(self, runner, config, _hermetic_home):
        log = _hermetic_home / ".memtomem" / "pruned_upstreams.json"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [
                        {
                            "name": "plain",
                            "source": {"kind": "claude-user"},
                            "original": {"command": "npx"},
                            "pruned_at": "2026-06-10T00:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})

        result = runner.invoke(cli, ["eject", "plain", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "backup log has a row" in result.output
        assert "kind=claude-user" in result.output
        assert "--to claude-user" in result.output

    @pytest.mark.parametrize("bad", [["x"], {"k": "v"}, 5])
    def test_a_backup_row_whose_kind_is_not_text_gives_no_target(
        self, runner, config, _hermetic_home, bad
    ):
        """A list or an object there is unhashable; the hint's set test raised."""
        log = _hermetic_home / ".memtomem" / "pruned_upstreams.json"
        log.parent.mkdir(parents=True, exist_ok=True)
        row = {"name": "plain", "source": {"kind": bad}, "original": {"command": "npx"}}
        log.write_text(json.dumps({"schema_version": 1, "entries": [row]}), encoding="utf-8")
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})

        result = runner.invoke(cli, ["eject", "plain", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        error = json.loads(result.stdout)["plan"][0]["error"]
        assert "backup log has a row for 'plain' (kind=?" in error
        assert "re-run with `--to TARGET`" in error

    def test_origin_less_backup_hint_preserves_recorded_path(self, runner, config, _hermetic_home):
        recorded = str(_hermetic_home / "archived" / ".mcp.json")
        log = _hermetic_home / ".memtomem" / "pruned_upstreams.json"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [
                        {
                            "name": "plain",
                            "source": {"kind": "mcp-json", "path": recorded},
                            "original": {"command": "npx"},
                            "pruned_at": "2026-06-10T00:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})

        result = runner.invoke(cli, ["eject", "plain", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert f"--to {shlex.quote(f'mcp-json:{recorded}')}" in result.output

    def test_origin_less_backup_hint_handles_unknown_kind(self, runner, config, _hermetic_home):
        log = _hermetic_home / ".memtomem" / "pruned_upstreams.json"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "entries": [
                        {
                            "name": "plain",
                            "source": {},
                            "original": {"command": "npx"},
                            "pruned_at": "2026-06-10T00:00:00Z",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})

        result = runner.invoke(cli, ["eject", "plain", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--to TARGET" in result.output
        assert "claude-project[:PATH]" in result.output
        assert "--to ?" not in result.output

    def test_to_denormalizes_and_strips_stm_fields(self, runner, config, tmp_path):
        target = tmp_path / ".mcp.json"
        self._seed_config(
            config,
            {
                "plain": {
                    "prefix": "p",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "@p"],
                    "env": {"A": "1"},
                    "compression": "auto",
                    "max_result_chars": 8000,
                }
            },
        )

        result = runner.invoke(
            cli, ["eject", "plain", "--yes", "--to", f"mcp-json:{target}", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        written = json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["plain"]
        assert written == {
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "@p"],
            "env": {"A": "1"},
        }
        assert "reconstructed" in result.output

    def test_to_usage_errors(self, runner, config):
        self._seed_config(config, {"plain": {"prefix": "p", "command": "npx"}})
        bad_kind = runner.invoke(
            cli, ["eject", "plain", "--yes", "--to", "cursor", *_cfg_args(config)]
        )
        assert bad_kind.exit_code == 2
        assert "--to must be one of" in bad_kind.output
        bad_path = runner.invoke(
            cli, ["eject", "plain", "--yes", "--to", "claude-user:/x", *_cfg_args(config)]
        )
        assert bad_path.exit_code == 2
        assert "does not take a :PATH" in bad_path.output

    # ── drift guard / duplicates / --keep ──

    def test_drift_guard_warns_and_restores_original(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        original = {"type": "stdio", "command": "npx", "args": ["-y", "@demo"]}
        entry = _eject_entry(original=original)
        entry["args"] = ["-y", "@demo", "--edited-after-import"]
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "modified after import" in result.output
        assert self._claude_user_servers(_hermetic_home)["demo"] == original

    @pytest.mark.parametrize("falsy_type", [0, False])
    def test_drift_guard_still_warns_for_an_original_with_a_falsy_type(
        self, runner, config, fake_claude_host, _hermetic_home, falsy_type
    ):
        """Discovery imported a falsy non-string ``type`` as stdio before
        #1267, so ``origin.original`` can carry one. Rejecting it in the
        normalizer would skip this comparison and restore the original with no
        word that the STM-side edit is being discarded."""
        original = {"type": falsy_type, "command": "npx", "args": ["-y", "@demo"]}
        entry = _eject_entry(original=original)
        entry["args"] = ["-y", "@demo", "--edited-after-import"]
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "modified after import" in result.output
        restored = self._claude_user_servers(_hermetic_home)["demo"]
        assert restored == original
        # ``0 == False`` in Python; the JSON value must keep its own type.
        assert type(restored["type"]) is type(falsy_type)

    @pytest.mark.parametrize("force", [False, True])
    @pytest.mark.parametrize(
        ("bad_type", "live_type"), [(1, None), (True, None), (True, 1), (1, True)]
    )
    def test_original_with_a_truthy_non_string_type_is_refused(
        self, runner, config, fake_claude_host, _hermetic_home, bad_type, live_type, force
    ):
        """STM's discovery never captures such an original (#1267), and
        ``--force`` does not waive the refusal. Restoring it verbatim would remove a working
        STM registration for a host entry STM's own discovery skips. With no
        live entry nothing else stops the write. A live one that differs only
        by ``1`` vs ``true`` gets the same refusal, not the ``--force`` hint of
        the no-clobber check. Keep the entry in both cases."""
        original = {"type": bad_type, "command": "npx", "args": ["-y", "@demo"]}
        self._seed_config(config, {"demo": _eject_entry(original=original)})
        # The recorded origin is Claude Code (user), so that is the target.
        target = _hermetic_home / ".claude.json"
        live = {} if live_type is None else {"demo": {**original, "type": live_type}}
        target.write_text(json.dumps({"mcpServers": live}), encoding="utf-8")
        before = target.read_bytes()

        flags = ["--force"] if force else []
        result = runner.invoke(cli, ["eject", "demo", "--yes", *flags, *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "origin.original has a 'type' that is not a string" in result.output
        assert "demo" in self._stm_servers(config)
        assert target.read_bytes() == before
        assert fake_claude_host["calls"] == []

    @pytest.mark.parametrize("force", [False, True])
    def test_live_target_with_a_truthy_non_string_type_is_refused(
        self, runner, config, fake_claude_host, _hermetic_home, force
    ):
        """A valid original against a live same-name entry whose ``type`` is
        ``true`` used to crash on normalizing the live entry (#1267). It is
        refused, ``--force`` included: an overwrite is verified by re-reading
        the entry, and if the host write changed nothing, the leftover
        ``type`` would count as schema loss, which ``--accept-schema-loss``
        accepts, releasing the STM entry."""
        original = {"command": "npx", "args": ["-y", "@demo"]}
        target = _hermetic_home / ".claude.json"
        target.write_text(
            json.dumps({"mcpServers": {"demo": {"type": True, **original}}}),
            encoding="utf-8",
        )
        before = target.read_bytes()
        self._seed_config(config, {"demo": _eject_entry(original=original)})
        flags = ["--force", "--accept-schema-loss"] if force else []

        result = runner.invoke(cli, ["eject", "demo", "--yes", *flags, *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        assert "the target's 'demo' has a 'type' that is not a string" in result.output
        assert target.read_bytes() == before
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_cursor_project_synthetic_cwd_does_not_trigger_drift_warning(
        self, runner, config, fake_claude_host, _hermetic_home, tmp_path
    ):
        """Cursor's implicit project cwd is not an STM-side edit (#955)."""
        project = tmp_path / "repo"
        original = {"command": "npx", "args": ["-y", "@demo"]}
        entry = _eject_entry(
            kind="cursor-project",
            path=str(project / ".cursor" / "mcp.json"),
            original=original,
        )
        entry["cwd"] = str(project)
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(
            cli,
            ["eject", "demo", "--yes", "--to", "claude-user", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert "modified after import" not in result.output
        assert self._claude_user_servers(_hermetic_home)["demo"] == original

    def test_cursor_project_changed_cwd_still_triggers_drift_warning(
        self, runner, config, fake_claude_host, tmp_path
    ):
        """The origin path anchors cwd identity instead of hiding real edits."""
        project = tmp_path / "repo"
        entry = _eject_entry(
            kind="cursor-project",
            path=str(project / ".cursor" / "mcp.json"),
        )
        entry["cwd"] = str(tmp_path / "different-repo")
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(
            cli,
            ["eject", "demo", "--yes", "--to", "claude-user", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert "modified after import" in result.output

    def test_pruned_duplicates_reported_not_restored(self, runner, config, fake_claude_host):
        self._seed_config(
            config,
            {
                "demo": _eject_entry(
                    duplicates=[
                        {"kind": "claude-desktop", "pruned": True, "pruned_at": "x"},
                        {"kind": "mcp-json", "path": "/p/.mcp.json", "pruned": False},
                    ]
                )
            },
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "also pruned from Claude Desktop" in result.output
        assert "pruned_upstreams.json" in result.output
        # Only the primary restore shell-out — duplicates are not written.
        assert len([c for c in fake_claude_host["calls"] if c["cmd"][2] == "add-json"]) == 1

    _NOT_TEXT = [5, 1.5, True, ["x"], {"k": "v"}, None, False, 0]

    @pytest.mark.parametrize("bad", _NOT_TEXT)
    def test_json_a_reconstructed_command_that_is_not_a_string_fails_the_plan(
        self, runner, config, fake_claude_host, bad
    ):
        """With no captured original the host entry is built from the STM
        entry. A truthy value ended in an ``AttributeError`` with no ``--json``
        document (#1899); a falsy one was written to the host, and the STM
        entry removed."""
        entry = _eject_entry()
        entry["command"] = bad
        del entry["origin"]["original"]
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert data["plan"][0]["error"] == (
            "'command' is not a string — fix it in the proxy config by hand"
        )
        assert fake_claude_host["calls"] == []
        assert self._stm_servers(config)["demo"]["command"] == bad

    @pytest.mark.parametrize("bad", _NOT_TEXT)
    def test_a_captured_original_is_restored_whatever_the_stm_command_holds(
        self, runner, config, fake_claude_host, _hermetic_home, bad
    ):
        """The original is what gets written, so the STM entry's ``command``
        only has to be read without raising. Falsy values always were."""
        entry = _eject_entry()
        entry["command"] = bad
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["ok"] is True
        assert self._claude_user_servers(_hermetic_home)["demo"] == entry["origin"]["original"]
        assert "demo" not in self._stm_servers(config)

    @pytest.mark.parametrize("stray", [False, None, 5])
    def test_a_captured_remote_original_with_a_stray_command_is_restored_as_captured(
        self, runner, config, fake_claude_host, _hermetic_home, stray
    ):
        """Discovery captures such an original, and it is written as captured:
        its ``command`` is not checked, so the round trip keeps working."""
        original = {"type": "http", "url": "https://example.com/mcp", "command": stray}
        entry = {
            "prefix": "dm",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "origin": {
                "source": {"kind": "claude-user"},
                "imported_at": "x",
                "duplicates": [],
                "original": original,
            },
        }
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert self._claude_user_servers(_hermetic_home)["demo"] == original
        assert "demo" not in self._stm_servers(config)

    @pytest.mark.parametrize("bad", [False, 0, None, 5])
    def test_a_reconstructed_remote_entry_ignores_a_stray_command(
        self, runner, config, fake_claude_host, _hermetic_home, bad
    ):
        """Positive control for the refusal above: a remote entry's host
        entry carries no ``command``, so the value is never written."""
        entry = {
            "prefix": "dm",
            "transport": "sse",
            "url": "https://example.com/sse",
            "command": bad,
            "origin": {"source": {"kind": "claude-user"}, "imported_at": "x", "duplicates": []},
        }
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert self._claude_user_servers(_hermetic_home)["demo"] == {
            "type": "sse",
            "url": "https://example.com/sse",
        }

    @pytest.mark.parametrize("bad", [5, 1.5, True, "s", {"k": "v"}])
    def test_duplicates_that_are_not_a_list_hold_no_rows(
        self, runner, config, fake_claude_host, _hermetic_home, bad
    ):
        """A non-zero number or ``true`` there ended in a ``TypeError`` (#1898)."""
        entry = _eject_entry()
        entry["origin"]["duplicates"] = bad
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["plan"][0]["pruned_duplicates"] == []
        assert self._claude_user_servers(_hermetic_home)["demo"] == entry["origin"]["original"]

    @pytest.mark.parametrize("bad", [["x"], {"k": "v"}, 5])
    def test_a_source_kind_that_is_not_text_names_no_origin(
        self, runner, config, fake_claude_host, bad
    ):
        """A list or an object there is unhashable, and the lookup raised."""
        entry = _eject_entry()
        entry["origin"]["source"]["kind"] = bad
        self._seed_config(config, {"demo": entry})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)
        error = data["plan"][0]["error"]
        assert error.startswith("no usable origin recorded")
        assert "re-run with `--to TARGET`" in error
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    @pytest.mark.parametrize("bad", [["x"], {"k": "v"}])
    def test_a_pruned_duplicate_whose_kind_is_not_text_is_still_reported(
        self, runner, config, fake_claude_host, bad
    ):
        self._seed_config(
            config, {"demo": _eject_entry(duplicates=[{"kind": bad, "pruned": True}])}
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["plan"][0]["pruned_duplicates"] == [str(bad)]

    def test_keep_restores_but_retains_stm_entry(
        self, runner, config, fake_claude_host, _hermetic_home
    ):
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "demo", "--yes", "--keep", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "demo" in self._claude_user_servers(_hermetic_home)
        assert "demo" in self._stm_servers(config)
        assert "dual-registered" in result.output
        assert "mms prune" in result.output

    # ── command plumbing ──

    def test_dry_run_writes_nothing(self, runner, config, fake_claude_host):
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "demo", "--dry-run", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "Dry run" in result.output
        assert fake_claude_host["calls"] == []
        assert "demo" in self._stm_servers(config)

    def test_unejectable_plan_escapes_name_and_reason_but_not_json(self, runner, config):
        """The refusal line folds in both the STM key and whatever the
        resolver put in the reason — here a recorded origin path (#755).
        Only the printed copy is escaped: the same values reach ``--json``
        as ``name`` and ``error``, where a caller compares them against
        the config it just read."""
        self._seed_config(
            config,
            {"ev\ril": _eject_entry(kind="claude-project", path="/no/such\rdir")},
        )

        result = runner.invoke(cli, ["eject", "ev\ril", "--dry-run", *_cfg_args(config)])
        assert "ev\\u000Dil: " in result.output
        assert "/no/such\\u000Ddir" in result.output
        assert "\r" not in result.output

        result = runner.invoke(cli, ["eject", "ev\ril", "--dry-run", "--json", *_cfg_args(config)])
        data = json.loads(result.stdout)
        row = data["plan"][0]
        assert row["name"] == "ev\ril"
        assert "/no/such\rdir" in row["error"]

    def test_failed_host_write_escapes_the_writers_message(
        self, runner, config, monkeypatch, fake_claude_host
    ):
        """The failure list quotes what the host writer reported — the
        claude CLI's stderr or an OS error naming the target file, neither
        of which passed through any validation of ours (#755). It prints
        while the STM entry is deliberately still in place, so the user is
        reading it to decide what to retry."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed_config(config, {"demo": _eject_entry()})
        monkeypatch.setattr(
            proxy_mod,
            "_eject_host_write",
            lambda _plan: (False, "boom\rRestored to host and removed from STM:"),
        )

        result = runner.invoke(cli, ["eject", "demo", "--yes", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "boom\\u000DRestored to host and removed from STM:" in result.output
        assert "\r" not in result.output
        # The entry stays — a failed host write must never orphan it.
        assert "demo" in self._stm_servers(config)

    def test_non_tty_without_yes_exits_1(self, runner, config, fake_claude_host):
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "demo", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "--yes" in result.output
        assert fake_claude_host["calls"] == []

    def test_self_reference_refused(self, runner, config):
        entry = _eject_entry(command="memtomem-stm", args=[])
        entry["origin"]["original"] = {"command": "memtomem-stm"}
        self._seed_config(config, {"self": entry})

        result = runner.invoke(cli, ["eject", "self", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "STM's own registration" in result.output

    def test_module_form_self_reference_refused(self, runner, config):
        args = ["-P", "-m", "memtomem_stm"]
        entry = _eject_entry(command="/venv/bin/python", args=args)
        self._seed_config(config, {"renamed": entry})

        result = runner.invoke(cli, ["eject", "renamed", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "STM's own registration" in result.output

    def test_bundled_demo_server_is_not_a_self_reference(self, runner, config):
        from memtomem_stm.cli.proxy import _resolve_eject_plan

        args = ["-P", "-m", "memtomem_stm.demo_server"]
        entry = _eject_entry(command="/venv/bin/python", args=args)
        plan = _resolve_eject_plan(
            "demo",
            entry,
            None,
            proxy_config=config,
            force=False,
            allow_argv_secrets=False,
            interactive=False,
        )
        assert plan.error != "refusing to eject STM's own registration"

    def test_unknown_name_errors(self, runner, config):
        self._seed_config(config, {"demo": _eject_entry()})

        result = runner.invoke(cli, ["eject", "ghost", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        assert "not configured: ghost" in result.output

    def test_partial_failure_exits_1_but_completes_others(
        self, runner, config, tmp_path, fake_claude_host
    ):
        """One entry failing must not stop the others — per-entry isolation
        with a non-zero exit, matching the prune reporting convention."""
        target = tmp_path / ".mcp.json"
        ok_original = {"command": "npx", "args": ["-y", "@ok"]}
        self._seed_config(
            config,
            {
                "ok": _eject_entry(kind="mcp-json", path=str(target), original=ok_original),
                "bad": _eject_entry(),
            },
        )
        fake_claude_host["rc"] = 1
        fake_claude_host["stderr"] = "boom"

        result = runner.invoke(cli, ["eject", "ok", "bad", "--yes", *_cfg_args(config)])

        assert result.exit_code == 1
        servers = self._stm_servers(config)
        assert "ok" not in servers  # succeeded and was removed
        assert "bad" in servers  # failed and was kept
        assert json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["ok"] == ok_original

    # ── --json result summary (#614) ──

    def test_json_dry_run_plan_rows_without_payload(self, runner, config, tmp_path):
        """Plan rows mirror the human display; ``_EjectPlan.payload`` (the
        verbatim host entry, secrets included) is never serialized."""
        target = tmp_path / ".mcp.json"
        original = {"command": "npx", "env": {"TOKEN": "sekret_val"}}
        self._seed_config(
            config, {"demo": _eject_entry(kind="mcp-json", path=str(target), original=original)}
        )
        result = runner.invoke(cli, ["eject", "demo", "--dry-run", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["action"] == "eject" and data["ok"] is True and data["dry_run"] is True
        row = data["plan"][0]
        assert row["name"] == "demo" and row["write"] == "restore" and row["verbatim"] is True
        assert row["target"] == {"kind": "mcp-json", "path": str(target)}
        assert data["restored"] == [] and data["failed"] == []
        assert "sekret_val" not in result.stdout

    def test_json_without_yes_refuses_with_exit_2(self, runner, config, monkeypatch, tmp_path):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        target = tmp_path / ".mcp.json"
        self._seed_config(config, {"demo": _eject_entry(kind="mcp-json", path=str(target))})
        result = runner.invoke(cli, ["eject", "demo", "--json", *_cfg_args(config)])
        assert result.exit_code == 2
        data = json.loads(result.stdout)
        assert data["error"] == "confirmation_required"
        assert not target.exists()  # no writes before the refusal

    def test_json_success_shape_and_stderr_note(self, runner, config, tmp_path):
        target = tmp_path / ".mcp.json"
        original = {"command": "npx", "env": {"TOKEN": "sekret_val"}}
        self._seed_config(
            config, {"demo": _eject_entry(kind="mcp-json", path=str(target), original=original)}
        )
        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["ok"] is True
        assert data["restored"] == ["demo"] and data["removed_from_stm"] == ["demo"]
        assert "demo" not in self._stm_servers(config)
        # Success path never serializes the payload — secret stays out of stdout.
        assert "sekret_val" not in result.stdout
        # Last upstream gone → self-deregistration note moves to stderr.
        assert "claude mcp remove memtomem-stm" in result.stderr

    def test_json_keep_leaves_removed_from_stm_empty(self, runner, config, tmp_path):
        target = tmp_path / ".mcp.json"
        self._seed_config(config, {"demo": _eject_entry(kind="mcp-json", path=str(target))})
        result = runner.invoke(
            cli, ["eject", "demo", "--keep", "--yes", "--json", *_cfg_args(config)]
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["keep"] is True
        assert data["restored"] == ["demo"] and data["removed_from_stm"] == []
        assert "demo" in self._stm_servers(config)

    def test_json_host_write_failure_row_carries_manual_hint(
        self, runner, config, fake_claude_host
    ):
        self._seed_config(config, {"demo": _eject_entry()})
        fake_claude_host["rc"] = 1
        fake_claude_host["stderr"] = "unknown command add-json"
        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        data = json.loads(result.stdout)  # stderr diagnostics must not corrupt stdout
        assert data["ok"] is False
        assert data["failed"][0]["name"] == "demo"
        assert data["failed"][0]["hint"].startswith("claude mcp add-json demo")
        assert "demo" in self._stm_servers(config)

    def test_json_secret_gate_fails_plan_without_prompt(self, runner, config, monkeypatch):
        """In --json mode the secret gate never prompts, even on a TTY —
        the entry fails at plan time with the non-TTY wording."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        original = {"command": "npx", "env": {"GITHUB_TOKEN": "ghp_secret"}}
        self._seed_config(config, {"demo": _eject_entry(original=original)})
        result = runner.invoke(cli, ["eject", "demo", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert "--allow-argv-secrets" in data["plan"][0]["error"]
        assert "demo" in self._stm_servers(config)


class TestDenormalizeClientEntry:
    """Unit pins for the degraded inverse of ``_normalize_client_entry``."""

    def test_stdio_strips_stm_fields_and_warns_on_env_filter(self):
        from memtomem_stm.cli.proxy import _denormalize_client_entry

        payload, warnings = _denormalize_client_entry(
            {
                "prefix": "p",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "@p"],
                "env": {"A": "1"},
                "compression": "auto",
                "max_result_chars": 8000,
                "surfacing_enabled": False,
            }
        )
        assert payload == {
            "type": "stdio",
            "command": "npx",
            "args": ["-y", "@p"],
            "env": {"A": "1"},
        }
        assert any("filtered at import time" in w for w in warnings)

    def test_streamable_http_maps_to_host_http_type(self):
        from memtomem_stm.cli.proxy import _denormalize_client_entry

        payload, warnings = _denormalize_client_entry(
            {"prefix": "p", "transport": "streamable_http", "url": "https://x/mcp"}
        )
        assert payload == {"type": "http", "url": "https://x/mcp"}
        assert any("headers" in w for w in warnings)

    def test_headers_carried_when_present(self):
        from memtomem_stm.cli.proxy import _denormalize_client_entry

        payload, warnings = _denormalize_client_entry(
            {
                "prefix": "p",
                "transport": "sse",
                "url": "https://x/sse",
                "headers": {"Authorization": "Bearer t"},
            }
        )
        assert payload == {
            "type": "sse",
            "url": "https://x/sse",
            "headers": {"Authorization": "Bearer t"},
        }
        assert not any("headers" in w for w in warnings)


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="flock is POSIX-only; write_lock is documented as a no-op on Windows",
)
class TestConfigWriteLock:
    """Every ``stm_proxy.json`` mutator runs under the cross-process
    ``~/.memtomem/.stm_proxy.lock`` (#475 PR2). Locking only prune/eject
    would leave a hole: an unlocked ``add`` holding a stale load could save
    over a locked command's result. Read paths and ``--dry-run`` skip it."""

    @staticmethod
    def _hold_lock(home: Path):
        """Hold the config lock through a raw fd, as a foreign process would."""
        import fcntl
        from contextlib import contextmanager

        @contextmanager
        def held():
            lock = home / ".memtomem" / ".stm_proxy.lock"
            lock.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            finally:
                os.close(fd)

        return held()

    @pytest.fixture(autouse=True)
    def _fast_timeout(self, monkeypatch):
        from memtomem_stm.mms import state as mms_state

        monkeypatch.setattr(mms_state, "WRITE_LOCK_TIMEOUT_SECONDS", 0.2)

    def _seed(self, config: Path) -> None:
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {"srv": {"prefix": "s", "command": "npx"}},
                }
            ),
            encoding="utf-8",
        )

    @pytest.mark.parametrize(
        "argv",
        [
            ["add", "other", "--prefix", "o", "--command", "npx"],
            ["remove", "srv", "--yes"],
            ["surfacing", "srv", "off"],
            ["prune", "--all", "--yes"],
            ["init"],
            ["eject", "srv", "--yes"],
            ["tune", "--apply", "--yes"],
        ],
        ids=["add", "remove", "surfacing-write", "prune", "init", "eject", "tune-apply"],
    )
    def test_mutators_fail_cleanly_when_lock_held(self, runner, config, argv, _hermetic_home):
        self._seed(config)
        if argv == ["init"]:
            # init aborts on an existing config before doing anything; give
            # it a fresh path so it reaches the lock acquisition.
            cfg_args = ["--config", str(config.parent / "fresh.json")]
        else:
            cfg_args = _cfg_args(config)
        with self._hold_lock(_hermetic_home):
            result = runner.invoke(cli, [*argv, *cfg_args])
        assert result.exit_code == 1
        assert "timed out" in result.output
        assert "mutating the proxy config" in result.output

    def test_lock_timeout_renders_json_envelope_in_json_mode(self, runner, config, _hermetic_home):
        """The lock is acquired before the callback runs, so the commands'
        own --json error handling can never see a timeout — the decorator
        must render the envelope itself (#614, codex #644 R1). Exit code
        stays 1; stdout is exactly one JSON document."""
        self._seed(config)
        with self._hold_lock(_hermetic_home):
            result = runner.invoke(cli, ["remove", "srv", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        assert result.stdout.lstrip().startswith("{")
        data = json.loads(result.stdout)
        assert data["action"] == "remove" and data["ok"] is False
        assert data["error"] == "config_lock_timeout"
        assert "timed out" in data["message"]
        # Human diagnostics still land on stderr.
        assert "timed out" in result.stderr

    def test_init_lock_timeout_renders_json_envelope(self, runner, config, _hermetic_home):
        with self._hold_lock(_hermetic_home):
            result = runner.invoke(
                cli,
                [
                    "init",
                    "--demo",
                    "--client",
                    "skip",
                    "--no-validate",
                    "--lang",
                    "en",
                    "--json",
                    *_cfg_args(config),
                ],
            )
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["action"] == "init"
        assert payload["error"] == "config_lock_timeout"
        assert "timed out" in payload["message"]
        assert "timed out" in result.stderr

    def test_lock_timeout_json_envelope_is_opt_in(self, runner, config, _hermetic_home):
        """`mms tune` also names its flag ``as_json`` but is NOT opted in
        to the JSON timeout envelope (its --json is a preview-only mode) —
        pins that the decorator keys on json_envelope, not on flag-name
        sniffing (codex #644 R2)."""
        self._seed(config)
        with self._hold_lock(_hermetic_home):
            # --json + --apply is a usage error inside the callback, but the
            # held lock times out first (same precedence as main for every
            # mutator); a non-opted-in command must keep text rendering.
            result = runner.invoke(cli, ["tune", "--apply", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert result.stderr.startswith("Error: ")
        assert "timed out" in result.stderr

    def test_tune_json_preview_neither_locks_nor_writes(
        self, runner, config, monkeypatch, tmp_path, _hermetic_home
    ):
        """A ``tune --json`` preview skips the config lock and never saves, so it
        cannot meet the lock or write failures docs/cli.md lists (#1605)."""
        from memtomem_stm.cli import proxy as proxy_mod

        metrics_db = tmp_path / "metrics.db"
        TestTune._seed_config(config, metrics_db)
        TestTune._seed_metrics(metrics_db)
        before = config.read_bytes()

        def refuse(*_args, **_kwargs):
            raise AssertionError("a tune --json preview must not write the config")

        monkeypatch.setattr(proxy_mod, "_save", refuse)
        monkeypatch.setattr(proxy_mod, "_backup_config_snapshot", refuse)
        with self._hold_lock(_hermetic_home):
            result = runner.invoke(cli, ["tune", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        (change,) = json.loads(result.stdout)["changes"]
        assert (change["tool"], change["recommended"]) == ("big_tool", "24000")
        assert config.read_bytes() == before

    def test_read_and_dry_run_paths_skip_lock(self, runner, config, monkeypatch, _hermetic_home):
        """`surfacing NAME` (read), `prune --dry-run`, and `tune` without
        --apply never write, so a held lock must not block them — mirrors
        the mms ``--plan`` skip."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._seed(config)
        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [])
        with self._hold_lock(_hermetic_home):
            read = runner.invoke(cli, ["surfacing", "srv", *_cfg_args(config)])
            dry = runner.invoke(cli, ["prune", "--all", "--dry-run", *_cfg_args(config)])
            eject_dry = runner.invoke(
                cli,
                ["eject", "srv", "--dry-run", "--to", "claude-user", *_cfg_args(config)],
            )
            tune_preview = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert read.exit_code == 0, read.output
        assert "surfacing for 'srv': on" in read.output
        assert dry.exit_code == 0, dry.output
        assert eject_dry.exit_code == 0, eject_dry.output
        assert tune_preview.exit_code == 0, tune_preview.output

    def test_concurrent_prunes_serialize_and_lose_no_backup_rows(
        self, config, monkeypatch, _hermetic_home
    ):
        """Two concurrent prune spans serialize on the lock: the second's
        backup append happens strictly after the first's host delete
        finishes, so the read-modify-write log append can't lose rows."""
        import threading

        from memtomem_stm.cli import proxy as proxy_mod
        from memtomem_stm.mms import state as mms_state

        # Override this class's 0.2s `_fast_timeout`: t2 must keep polling
        # while t1 deliberately parks inside its span.
        monkeypatch.setattr(mms_state, "WRITE_LOCK_TIMEOUT_SECONDS", 10.0)

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "alpha": {"prefix": "a", "command": "npx", "args": ["-y", "@alpha"]},
                        "beta": {"prefix": "b", "command": "npx", "args": ["-y", "@beta"]},
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            proxy_mod,
            "_discover_candidates",
            lambda _cwd: [_user_candidate("alpha"), _user_candidate("beta")],
        )

        t1_in_span = threading.Event()
        release_t1 = threading.Event()
        events: list[str] = []
        events_lock = threading.Lock()

        def fake_remove(name, scope):
            with events_lock:
                events.append(f"remove:{name}")
            if name == "alpha":
                t1_in_span.set()
                assert release_t1.wait(timeout=10)
            return (True, None)

        monkeypatch.setattr(proxy_mod, "_claude_mcp_remove", fake_remove)

        prune_cb = cli.commands["prune"].callback
        errors: list[BaseException] = []

        def run(name: str) -> None:
            try:
                prune_cb(
                    names=(name,),
                    config_path=str(config),
                    all_servers=False,
                    assume_yes=True,
                    dry_run=False,
                )
            except BaseException as exc:  # noqa: BLE001 — surfaced via `errors`
                errors.append(exc)

        t1 = threading.Thread(target=run, args=("alpha",))
        t2 = threading.Thread(target=run, args=("beta",))
        t1.start()
        assert t1_in_span.wait(timeout=10)
        t2.start()
        # t1 is parked inside its host delete, still holding the lock; give
        # t2 time to reach acquisition. It must not have appended: its whole
        # span waits on the lock.
        t2.join(timeout=0.5)
        assert t2.is_alive(), "t2 must block on the lock while t1 holds it"
        log = _read_backup_log(_hermetic_home)
        assert [r["name"] for r in log["entries"]] == ["alpha"]

        release_t1.set()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
        assert events == ["remove:alpha", "remove:beta"]

        log = _read_backup_log(_hermetic_home)
        assert [r["name"] for r in log["entries"]] == ["alpha", "beta"]


# ── init pruning beside a server named after the alias (#1861) ───────────


@pytest.mark.parametrize("registered", [{"mms"}, set()], ids=["alias-kept", "registered"])
def test_init_prunes_no_original_beside_a_kept_alias(runner, config, monkeypatch, registered):
    """The kept server may not be STM, and here it is one of the imported originals.

    Pruning would remove the entry just reported as kept and leave no STM
    registered. The second case is the control: a real registration prunes.
    Discovery and the ``claude`` CLI are scripted; no host config is written.
    """
    from memtomem_stm.cli import proxy as proxy_mod

    calls: list[list[str]] = []

    def fake_run(cmd, timeout=5, cwd=None):
        calls.append(list(cmd))
        missing = cmd[2] == "get" and cmd[3] not in registered
        return _FakeClaudeResult(returncode=1 if missing else 0)

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
    candidate = _cand("mms", entry={"transport": "stdio", "command": "some-other-server"})
    monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [candidate])

    result = runner.invoke(
        cli,
        ["init", "--no-validate", "--prune-originals", "--client", "claude", *_cfg_args(config)],
        input="all\n\n",
    )

    assert result.exit_code == 0, result.output
    assert config.exists()
    removed = ["claude", "mcp", "remove", "mms", "-s", "user"] in calls
    noted = "original client entries were left in place" in result.output
    assert (removed, noted) == ((False, True) if registered else (True, False)), result.output


@pytest.mark.parametrize("route", ["claude", "codex", "json", "claude-to-json"])
def test_every_route_that_keeps_an_alias_skips_the_prune(runner, config, monkeypatch, route):
    """Each route reports the kept server on its own; init must hear it from all of them.

    The command the note gives is run too: it must be one ``mms prune`` accepts.
    """
    from memtomem_stm.cli import proxy as proxy_mod

    def fake_run(cmd, timeout=5, cwd=None):
        if cmd[2] == "get":
            known = route in ("claude", "codex") and cmd[3] == "mms"
            return _FakeClaudeResult(returncode=0 if known else 1)
        return _FakeClaudeResult(returncode=1 if cmd[2] == "add" else 0)

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
    monkeypatch.setattr(proxy_mod, "_run_codex_mcp", fake_run)
    candidate = _cand("mms", entry={"transport": "stdio", "command": "some-other-server"})
    monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [candidate])
    pruned: list[object] = []
    monkeypatch.setattr(proxy_mod, "_handle_source_prune", lambda *a, **k: pruned.append(a))
    monkeypatch.chdir(config.parent)
    if "json" in route:
        text = json.dumps({"mcpServers": {"mms": {"command": "some-other-server"}}})
        Path(".mcp.json").write_text(text, encoding="utf-8")

    client = "claude" if route == "claude-to-json" else route
    result = runner.invoke(
        cli,
        ["init", "--no-validate", "--prune-originals", "--client", client, *_cfg_args(config)],
        input="all\n\n",
    )

    assert result.exit_code == 0, result.output
    assert "already has a server named 'mms'" in result.output
    assert pruned == []
    args = ["prune", "--all", "--config", str(config)]
    assert f"remove them with: {proxy_mod._shell_join(['mms', *args])}" in result.output
    assert runner.invoke(cli, [*args, "--dry-run"]).exit_code == 0


@pytest.mark.parametrize("stops", ["remove", "add", None])
def test_init_that_stops_at_the_registration_prunes_nothing(runner, config, monkeypatch, stops):
    """No STM is known to be registered then (#1864). ``None`` is the control."""
    from memtomem_stm.cli import proxy as proxy_mod

    def fake_run(cmd, timeout=5, cwd=None):
        if cmd[2] == stops:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return _FakeClaudeResult(returncode=0)

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
    candidate = _cand("files", entry={"transport": "stdio", "command": "npx"})
    monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: [candidate])
    pruned: list[object] = []
    monkeypatch.setattr(proxy_mod, "_handle_source_prune", lambda *a, **k: pruned.append(a))
    monkeypatch.chdir(config.parent)
    args = ["init", "--no-validate", "--prune-originals", "--client", "claude"]
    result = runner.invoke(
        cli, [*args, "--replace-registration", *_cfg_args(config)], input="all\n\n"
    )

    assert result.exit_code == (1 if stops else 0), result.output
    assert bool(pruned) is (stops is None)
    assert config.exists()  # saved before the registration step
    assert not Path(".mcp.json").exists()


# ── init --prune-originals integration ───────────────────────────────────


class TestInitPruneOriginals:
    """``mms init --prune-originals`` (and the TTY prompt variant) — the
    same ``_handle_source_prune`` machinery invoked inside the init flow so
    onboarding users don't need a separate ``mms prune`` round-trip. Keeps
    the bootstrap-only invariant: init still writes the STM config once,
    but now additionally offers to collapse the dual-path it just created."""

    def _stub_candidates(self, monkeypatch, candidates):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_discover_candidates", lambda _cwd: candidates)

    @pytest.fixture
    def fake_claude(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        state: dict = {"calls": [], "script": []}

        def fake_run(cmd, timeout=5, cwd=None):
            state["calls"].append(list(cmd))
            if state["script"]:
                nxt = state["script"].pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return nxt
            return _FakeClaudeResult(returncode=0)

        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", fake_run)
        return state

    @pytest.fixture(autouse=True)
    def _stub_mcp_integration(self, monkeypatch):
        """Disable the 3-way client-registration prompt — these tests are
        only exercising the downstream prune step. ``TestInitMcpRegistration``
        covers the registration half."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", lambda *_a, **_kw: None)

    def test_flag_prunes_scripted_non_tty(self, runner, config, monkeypatch, fake_claude):
        """``--prune-originals`` in a non-TTY scripted run must fire the prune
        unconditionally — this is the exact `mms init --mcp claude
        --prune-originals` path that the bug report called out."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--prune-originals", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert argvs == [["claude", "mcp", "remove", "docs-langchain", "-s", "user"]]
        assert "Removed from source client(s)" in result.output

    @pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege")
    def test_prune_marks_go_to_the_file_saved_not_a_retargeted_symlink(
        self, runner, tmp_path, monkeypatch, fake_claude
    ):
        """The prune's second save writes the file init saved and verified,
        not wherever a ``--config`` symlink points by then (#1733)."""
        from memtomem_stm.cli import proxy as proxy_mod

        saved = tmp_path / "a.json"
        other = tmp_path / "b.json"
        other.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")
        before = other.read_bytes()
        link = tmp_path / "link.json"
        link.symlink_to(saved)

        retargeted: list[bool] = []

        def retarget(*_a, **_kw) -> None:
            # After the first save, before the prune's: nothing marked yet.
            origin = json.loads(saved.read_text())["upstream_servers"]["docs-langchain"]["origin"]
            retargeted.append(origin["source"].get("pruned", False))
            link.unlink()
            link.symlink_to(other)

        monkeypatch.setattr(proxy_mod, "_run_mcp_integration", retarget)
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--prune-originals", *_cfg_args(link)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output
        assert retargeted == [False]
        assert other.read_bytes() == before
        origin = json.loads(saved.read_text())["upstream_servers"]["docs-langchain"]["origin"]
        assert origin["source"]["pruned"] is True

    def test_flag_reports_a_cursor_row_as_manual(self, runner, config, monkeypatch, fake_claude):
        """``--prune-originals`` on a Cursor-only import writes nothing and
        says so as a manual row, not as a failed removal (#955 review)."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "cursor-tool", "Cursor (user)", entry={"transport": "stdio", "command": "npx"}
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", "--prune-originals", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])
        assert "could not remove" not in result.output
        assert "~/.cursor/mcp.json" in result.output

    def test_no_flag_non_tty_preserves_hint_only(self, runner, config, monkeypatch, fake_claude):
        """Regression guard: the existing ``mms init`` scripted flow (no flag,
        non-TTY) must not suddenly start pruning. The #203 read-only
        invariant holds by default; only opt-in flips it."""
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="all\n\n",
        )
        assert result.exit_code == 0, result.output

        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])
        # Hint remains so the user has a manual path.
        assert "claude mcp remove docs-langchain -s user" in result.output
        # And no auto-prompt fired.
        assert "Remove from source(s)?" not in result.output

    def test_tty_prompt_accept_prunes(self, runner, config, monkeypatch, fake_claude):
        """TTY without flag → prompt fires, ``y`` accepts → prune."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        # _pick_imports uses questionary on TTY; stub it the same way the
        # add-prune tests do — we're exercising the post-pick prune branch,
        # not the picker itself.
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda cands: list(range(len(cands))))
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            # Inputs: accept default prefix (\n), then accept prune prompt (y\n).
            input="\ny\n",
        )
        assert result.exit_code == 0, result.output

        argvs = [c for c in fake_claude["calls"] if c[:3] == ["claude", "mcp", "remove"]]
        assert argvs == [["claude", "mcp", "remove", "docs-langchain", "-s", "user"]]

    def test_tty_prompt_decline_no_prune(self, runner, config, monkeypatch, fake_claude):
        """TTY + decline → no writes, manual hint still shown (same as the
        non-TTY default path so user behavior is consistent across paths)."""
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: True)
        monkeypatch.setattr(proxy_mod, "_pick_imports", lambda cands: list(range(len(cands))))
        self._stub_candidates(
            monkeypatch,
            [
                _cand(
                    "docs-langchain",
                    "Claude Code (user)",
                    entry={"transport": "stdio", "command": "npx"},
                ),
            ],
        )
        result = runner.invoke(
            cli,
            ["init", "--no-validate", *_cfg_args(config)],
            input="\nn\n",
        )
        assert result.exit_code == 0, result.output

        assert not any(c[:3] == ["claude", "mcp", "remove"] for c in fake_claude["calls"])
        assert "claude mcp remove docs-langchain -s user" in result.output


# ── remove command ───────────────────────────────────────────────────────


class TestRemove:
    def test_remove_existing_server_with_yes(self, runner, config):
        runner.invoke(cli, ["add", "fs", "--prefix", "fs", "--command", "x", *_cfg_args(config)])
        result = runner.invoke(cli, ["remove", "fs", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Removed server 'fs'" in result.output

        data = json.loads(config.read_text(encoding="utf-8"))
        assert "fs" not in data["upstream_servers"]

    def test_remove_nonexistent_server(self, runner, config):
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["remove", "ghost", "--yes", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_remove_missing_config_reports_config_not_found(self, runner, tmp_path):
        # A wrong --config path must be diagnosed as a missing CONFIG (like
        # prune/register), not as a missing server — _load's default empty
        # config used to make this report "server 'ghost' not found".
        missing = tmp_path / "nope.json"
        result = runner.invoke(cli, ["remove", "ghost", "--yes", "--config", str(missing)])
        assert result.exit_code == 1
        assert "config not found" in result.output
        assert "mms init" in result.output
        assert "server 'ghost'" not in result.output

    def test_remove_without_yes_requires_confirm(self, runner, config):
        runner.invoke(cli, ["add", "fs", "--prefix", "fs", "--command", "x", *_cfg_args(config)])
        # Simulate declining the confirm prompt.
        result = runner.invoke(cli, ["remove", "fs", *_cfg_args(config)], input="n\n")
        assert result.exit_code != 0
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "fs" in data["upstream_servers"]

    # ── --json result summary (#614) ──

    def test_json_success_shape(self, runner, config):
        runner.invoke(cli, ["add", "fs", "--prefix", "fs", "--command", "x", *_cfg_args(config)])
        result = runner.invoke(cli, ["remove", "fs", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["action"] == "remove" and data["ok"] is True
        assert data["name"] == "fs" and data["removed"] is True and data["warnings"] == []
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert "fs" not in saved["upstream_servers"]

    def test_json_without_yes_refuses_with_exit_2(self, runner, config):
        """--json never reaches the confirm prompt: no input is supplied, so
        a prompt would abort on EOF (exit 1) — the exit-2 envelope pins the
        refuse-don't-prompt contract."""
        runner.invoke(cli, ["add", "fs", "--prefix", "fs", "--command", "x", *_cfg_args(config)])
        result = runner.invoke(cli, ["remove", "fs", "--json", *_cfg_args(config)])
        assert result.exit_code == 2
        data = json.loads(result.stdout)
        assert data["ok"] is False and data["error"] == "confirmation_required"
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert "fs" in saved["upstream_servers"]

    def test_json_server_not_found_error_shape(self, runner, config):
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["remove", "ghost", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "server_not_found"

    def test_json_config_not_found_error_shape(self, runner, tmp_path):
        missing = tmp_path / "nope.json"
        result = runner.invoke(cli, ["remove", "g", "--yes", "--json", "--config", str(missing)])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "config_not_found" and data["path"] == str(missing.resolve())


# Lone surrogate: unpaired, so it cannot be encoded to UTF-8. Two ways in.
# From a config — ``"\ud800"`` is a legal JSON escape and ``_load`` is a plain
# ``json.loads`` with no character validation — and, on POSIX, from argv: an
# argument holding a byte that is not valid UTF-8 is decoded with
# ``surrogateescape``, which produces one in the U+DC80–U+DCFF range.
SURROGATE_NAME = "sr\ud800v"
ARGV_SURROGATE_NAME = "sr\udcffv"


def _write_surrogate_config(config: Path, *, sibling: bool = False) -> None:
    """Config carrying a server whose *name* holds a lone surrogate.

    Written with ``json.dumps``' default ``ensure_ascii=True``, which emits
    the ``\\ud800`` escape rather than raising — exactly the byte sequence a
    hand-edited config would contain.
    """
    servers: dict = {SURROGATE_NAME: {"prefix": "sx", "transport": "stdio", "command": "x"}}
    if sibling:
        servers["fs"] = {"prefix": "fs", "transport": "stdio", "command": "y"}
    config.write_text(json.dumps({"enabled": True, "upstream_servers": servers}), encoding="utf-8")


class TestJsonLoneSurrogate:
    """A lone surrogate in a ``--json`` payload used to crash the *report*
    (#757).

    ``json.dumps(..., ensure_ascii=False)`` left the surrogate raw in the
    returned string and ``click.echo`` raised ``UnicodeEncodeError`` encoding
    it — after the config write. Automation saw exit 1 and no parsable output
    for an operation that had in fact succeeded, the worst possible shape for
    a ``--json`` contract. Each test therefore asserts all three things that
    used to disagree: the exit code, a parsable document, and the mutation.
    """

    def test_remove_json_reports_after_deleting_a_surrogate_named_server(self, runner, config):
        _write_surrogate_config(config, sibling=True)
        result = runner.invoke(
            cli, ["remove", SURROGATE_NAME, "--yes", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["action"] == "remove" and data["ok"] is True and data["removed"] is True
        # Escaped on the wire, identical after decoding: the payload is a
        # value consumers read back, not display prose.
        assert data["name"] == SURROGATE_NAME
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert SURROGATE_NAME not in saved["upstream_servers"]

    def test_remove_json_not_found_is_a_single_parsable_document(self, runner, config):
        """The failure envelope goes through the same writer, and its
        ``message`` interpolates the raw name."""
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(
            cli, ["remove", SURROGATE_NAME, "--yes", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "server_not_found"
        assert data["name"] == SURROGATE_NAME

    def test_remove_json_rewrites_a_config_holding_a_surrogate_sibling(self, runner, config):
        """Removing a *clean* server from such a config still had to rewrite
        the file with the surrogate-bearing sibling in it — which crashed the
        write itself, before the report. The save is atomic, so no state was
        lost, but the command still exited 1 with no JSON.
        """
        _write_surrogate_config(config, sibling=True)
        result = runner.invoke(cli, ["remove", "fs", "--yes", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["removed"] is True
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert "fs" not in saved["upstream_servers"]
        # The untouched sibling survives the rewrite decoding to the same
        # name — it is escaped on disk, not dropped or mangled.
        assert SURROGATE_NAME in saved["upstream_servers"]

    def test_add_json_refuses_a_name_that_is_not_valid_utf8(self, runner, config):
        """Serializable is not the same as usable, so `add` declines.

        ``mms add $'s\\xffv' ...`` reaches this without any hand-edited config:
        on POSIX an argument holding a byte that is not valid UTF-8 is decoded
        with ``surrogateescape``. Writing it is safe now, but the name is the
        first component of the cache key and part of the Toolgraph contract
        fingerprint — both hash encoded bytes — so the entry would fail at the
        first proxied call instead. Refusing beats persisting that.

        (CliRunner takes the already-decoded ``str``; it exercises what the
        command does with such a name, not the OS-level argv decoding.)
        """
        result = runner.invoke(
            cli,
            ["add", ARGV_SURROGATE_NAME, "--prefix", "sx", "--command", "echo", "--json"]
            + _cfg_args(config),
        )

        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data["error"] == "invalid_name" and data["name"] == ARGV_SURROGATE_NAME
        assert not config.exists() or ARGV_SURROGATE_NAME not in json.loads(
            config.read_text(encoding="utf-8")
        ).get("upstream_servers", {})

    @pytest.mark.parametrize(
        ("argv", "field"),
        [
            (["--command", f"echo{ARGV_SURROGATE_NAME}"], "command"),
            (["--command", "echo", "--args", f'["{ARGV_SURROGATE_NAME}"]'], "args[0]"),
            (["--transport", "sse", "--url", f"https://x/{ARGV_SURROGATE_NAME}"], "url"),
            (["--command", "echo", "--env", f"TOKEN={ARGV_SURROGATE_NAME}"], "env['TOKEN']"),
        ],
    )
    def test_add_refuses_an_operational_field_that_is_not_valid_utf8(
        self, runner, config, argv, field
    ):
        """The name gate alone let the rest of the entry through.

        A `command` is spawned, a `url` dialled, `env` values handed to a
        child process — each encodes, so an entry carrying such a value saves
        and then cannot run. Before this branch the writer refused it, which
        means making `_save` succeed is what created the path; `mms add` exited
        0 and persisted a command ending in U+DCFF.

        The diagnostic names the exact position — `args[0]`, `env['TOKEN']` —
        and withholds the value: env and header values are routinely secrets
        and this text reaches CI logs. The env case pins both halves at once,
        since naming the key while hiding the value is the whole contract.
        """
        result = runner.invoke(cli, ["add", "srv", "--prefix", "sx", *argv] + _cfg_args(config))

        assert result.exit_code == 1
        assert f"{field} is not valid UTF-8" in result.output
        assert "value withheld" in result.output
        assert ARGV_SURROGATE_NAME not in result.output
        assert not config.exists() or "srv" not in json.loads(
            config.read_text(encoding="utf-8")
        ).get("upstream_servers", {})

    def test_remove_still_works_on_a_name_add_would_refuse(self, runner, config):
        """The refusal must not strand an already-broken config.

        Rejecting at creation only makes sense while the inspect-and-delete
        commands stay permissive — that is the whole point of escaping rather
        than validating at load.
        """
        _write_surrogate_config(config)
        result = runner.invoke(
            cli, ["remove", SURROGATE_NAME, "--yes", "--json", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["removed"] is True

    def test_remove_repairs_such_a_config_in_text_mode_too(self, runner, config):
        """Repair does not depend on passing ``--json``.

        The payload escaping here and #756's prose escaping meet on this
        command: the report goes through the JSON writer, the success line and
        confirmation prompt through `_disp`. Both are needed — either one alone
        leaves an encode on the path *after* the entry is deleted.
        """
        _write_surrogate_config(config)

        result = runner.invoke(cli, ["remove", SURROGATE_NAME, "--yes"] + _cfg_args(config))

        assert result.exit_code == 0, result.output
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert SURROGATE_NAME not in saved["upstream_servers"]

    def test_surfacing_toggle_reports_after_writing(self, runner, config):
        """The regression this PR's own writer fix created.

        Before it, `_save` raised and nothing was written. Once the write
        succeeds, the success line becomes a post-mutation crash unless it
        escapes the name — the exact shape #757 is about, on a command the
        issue never mentioned.
        """
        _write_surrogate_config(config)

        result = runner.invoke(cli, ["surfacing", SURROGATE_NAME, "off"] + _cfg_args(config))

        assert result.exit_code == 0, result.output
        saved = json.loads(config.read_text(encoding="utf-8"))
        assert saved["upstream_servers"][SURROGATE_NAME]["surfacing_enabled"] is False

    def test_init_json_still_reports_a_skipped_discovery_candidate(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The note must survive the ``--json`` setup envelope.

        That envelope captures stderr and used to consume it only on failure,
        so a *successful* run dropped every diagnostic — leaving the skip
        invisible on exactly the output mode automation reads.
        """
        home = tmp_path / "init-home"
        home.mkdir()
        set_home(monkeypatch, home)
        desktop = home / "Library/Application Support/Claude"
        desktop.mkdir(parents=True)
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setattr(
            proxy_mod, "_desktop_config_path", lambda: desktop / "claude_desktop_config.json"
        )
        (home / ".claude.json").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "bad\udcffname": {"command": "npx", "args": ["-y", "@b"]},
                        "good": {"command": "npx", "args": ["-y", "@g"]},
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MMS_NO_TUI", "1")

        result = runner.invoke(
            cli,
            ["init", "--client", "skip", "--no-validate", "--lang", "en", "--json"]
            + _cfg_args(config),
            input="\n",  # accept the default candidate selection
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)  # stdout stays exactly one JSON document
        assert payload["ok"] is True
        assert "bad\udcffname" not in payload["servers"]
        assert "not valid UTF-8" in result.stderr

    def test_entry_gate_names_the_field_and_withholds_every_value(self):
        """The contract all three create paths share.

        `init`'s manual branch is gated the same way but cannot be driven
        end-to-end here — `CliRunner` encodes its `input` to UTF-8, so such a
        value cannot be typed at its prompt in a test. Pin the helper against
        the entry shape that branch builds instead; the `add` path covers the
        wiring end-to-end.
        """
        from memtomem_stm.utils.json_out import unencodable_field

        entry = {
            "prefix": "sx",
            "transport": "stdio",
            "command": f"echo{ARGV_SURROGATE_NAME}",
            "args": ["-y", "@pkg"],
            "env": {"TOKEN": "sekret"},
        }
        found = unencodable_field(entry)
        assert found == "command"
        # A clean entry passes, and no value ever appears in the result.
        entry["command"] = "echo"
        assert unencodable_field(entry) is None
        entry["env"]["TOKEN"] = ARGV_SURROGATE_NAME
        assert unencodable_field(entry) == "env['TOKEN']"
        assert "sekret" not in str(unencodable_field(entry))

    def test_text_mode_read_legs_render_the_name_escaped(self, runner, config):
        """The two escapes meet here, and each covers a leg the other cannot.

        `--json` needs the surrogate escaped as data a parser decodes back;
        the printed table needs it escaped as text a reader can see. This
        leg was the one still raising while only the JSON half existed —
        the prose sites #756 deferred to #755, landed since. Pinned across
        all three read-only text legs so a regression in either escape shows
        up as a crash here rather than as a silent gap.
        """
        _write_surrogate_config(config)

        for argv in (["list"], ["health", "--timeout", "1"], ["doctor", "--timeout", "1"]):
            result = runner.invoke(cli, argv + _cfg_args(config))
            # `doctor` exits 1 on its own FAIL contract (the probe cannot
            # reach the server), which is not a crash — assert on the
            # exception instead of the code.
            assert not isinstance(result.exception, UnicodeEncodeError), argv
            assert "sr\\uD800v" in result.output, argv

    def test_list_json_renders_a_surrogate_named_server(self, runner, config):
        """Read-only legs never mutate, but they crashed on any config
        holding such a name — with a traceback instead of a diagnosis."""
        _write_surrogate_config(config)
        result = runner.invoke(cli, ["list", "--json", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert SURROGATE_NAME in json.loads(result.stdout)["servers"]


class TestOriginFullyPruned:
    """The shared every-source predicate behind the ``mms list`` pruned
    marker and the ``mms remove`` orphaning hint. Strict types by design:
    provenance is written by our own pydantic-backed writers, so malformed
    shapes mean a hand-edited config — the predicate answers False rather
    than letting truthiness back an unproven "registered nowhere" claim
    (codex R2)."""

    def _origin(self, *, pruned=True, duplicates=None) -> dict:
        return {
            "schema_version": 1,
            "source": {"kind": "claude-user", "pruned": pruned},
            "duplicates": [] if duplicates is None else duplicates,
            "imported_at": "2026-06-11T00:00:00Z",
            "original": {"command": "npx"},
        }

    def test_fully_pruned_with_and_without_duplicates(self):
        from memtomem_stm.cli.proxy import _origin_fully_pruned

        assert _origin_fully_pruned(self._origin()) is True
        assert (
            _origin_fully_pruned(
                self._origin(duplicates=[{"kind": "claude-desktop", "pruned": True}])
            )
            is True
        )

    def test_unpruned_source_or_duplicate(self):
        from memtomem_stm.cli.proxy import _origin_fully_pruned

        assert _origin_fully_pruned(self._origin(pruned=False)) is False
        assert (
            _origin_fully_pruned(
                self._origin(duplicates=[{"kind": "claude-desktop", "pruned": False}])
            )
            is False
        )

    def test_malformed_provenance_is_never_fully_pruned(self):
        """Truthy-but-not-True values and wrong container shapes must not
        classify as pruned: `"false"` is a truthy string, a dict
        ``duplicates`` would iterate its keys, and a non-dict duplicate
        row can't prove anything about its source."""
        from memtomem_stm.cli.proxy import _origin_fully_pruned

        assert _origin_fully_pruned(None) is False
        assert _origin_fully_pruned("pruned") is False
        assert _origin_fully_pruned({"source": "claude-user"}) is False
        assert _origin_fully_pruned(self._origin(pruned="false")) is False
        assert _origin_fully_pruned(self._origin(pruned=1)) is False
        assert (
            _origin_fully_pruned(self._origin(duplicates={"kind": "x", "pruned": False})) is False
        )
        assert _origin_fully_pruned(self._origin(duplicates=["claude-desktop"])) is False
        # Falsy values are not an empty list either; ``or []`` read them as one.
        for falsy in (0, False, "", {}, None):
            origin = {**self._origin(), "duplicates": falsy}
            assert _origin_fully_pruned(origin) is False, falsy
        # Positive control: the key left out is no duplicates.
        origin = self._origin()
        del origin["duplicates"]
        assert _origin_fully_pruned(origin) is True
        assert (
            _origin_fully_pruned(self._origin(duplicates=[{"kind": "x", "pruned": "false"}]))
            is False
        )


class TestRemoveEjectHint:
    """``mms remove`` warns before deleting the only registration of an
    imported entry whose host original was pruned — the exact scenario
    #475 exists for ("registered nowhere"). The hint is advisory: it
    precedes the confirm prompt and never blocks the removal."""

    def _imported_entry(self, *, pruned: bool = True, duplicates: list | None = None) -> dict:
        return {
            "prefix": "gh",
            "transport": "stdio",
            "command": "npx",
            "origin": {
                "schema_version": 1,
                "source": {"kind": "claude-user", "pruned": pruned},
                "duplicates": duplicates or [],
                "imported_at": "2026-06-11T00:00:00Z",
                "original": {"command": "npx"},
            },
        }

    def _seed(self, config, entry: dict) -> None:
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"gh": entry}}),
            encoding="utf-8",
        )

    def _eject_argv(self, hint: str) -> list[str]:
        """Parse the ``mms eject ...`` command out of the rendered hint.

        Splits with the platform-aware ``_split_args`` (the inverse of the
        ``_shell_join`` the hint renders through), so a Windows config path
        with backslashes round-trips instead of being chewed up by POSIX
        ``shlex.split`` — the Windows suite gates merge too."""
        from memtomem_stm.cli.proxy import _split_args

        marker = "run: "
        line = next(ln for ln in hint.splitlines() if marker in ln)
        return _split_args(line.split(marker, 1)[1])

    def test_hint_shell_quotes_server_name(self):
        """`name` is a server name (a config key — arbitrary string, not
        validated for shell safety). A whitespace name must stay one argv
        token in the pasted `mms eject` command (#743). The hint also names
        the active config and guards the name with ``--`` (#746)."""
        from memtomem_stm.cli.proxy import _remove_eject_hint

        custom = Path("/tmp/custom.json")
        hint = _remove_eject_hint("my server", self._imported_entry(), custom)
        assert hint is not None
        # Build the expected config token from ``str(custom)`` — it differs
        # by separator across platforms; a hard-coded POSIX literal would
        # spuriously fail the Windows suite.
        assert self._eject_argv(hint) == [
            "mms",
            "eject",
            "--config",
            str(custom),
            "--",
            "my server",
        ]

    def test_hint_control_char_name_renders_diagnostic(self):
        """A server name (config key) carrying a newline can't render a runnable
        ``mms eject`` command — pasted it would submit a truncated command and
        run the tail (#751). The embedded restore command collapses to the
        non-executable diagnostic, leaving no ``mms eject`` fragment to paste.
        The surrounding prose keeps rendering, with the name display-escaped by
        ``_disp`` rather than printed raw (#754) — the two guards cover the two
        halves of the same hint."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _remove_eject_hint

        hint = _remove_eject_hint("bad\nname", self._imported_entry(), Path("/tmp/custom.json"))
        assert hint is not None
        assert _HINT_UNRENDERABLE in hint
        assert "mms eject" not in hint
        assert "'bad\\u000Aname'" in hint
        assert "bad\nname" not in hint

    def test_hint_esc_bearing_name_escapes_prose_and_drops_command(self):
        """The two halves must agree about the same character. An ESC does not
        break a paste — `shlex` quotes it faithfully — so before #754 the command
        leg let it through, as it did for every member outside the original
        CR/LF/NUL subset it already refused. Both legs printed an ESC-bearing
        name raw then; escaping only the prose would have made that worse rather
        than better, leaving an escaped name in the sentence and a live ESC in
        the `mms eject` command on the very next line. Widening the refusal is
        what keeps the two legs consistent.

        Asserted after `click.unstyle`, which strips the app's own `_warn`
        styling around `Note:`. That styling is real ANSI on purpose — it is
        what the composition rule on `_disp` protects, and asserting on the raw
        string would flag it as if it were injected."""
        import click

        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _remove_eject_hint

        hint = _remove_eject_hint(
            "srv\x1b[31mEVIL", self._imported_entry(), Path("/tmp/custom.json")
        )
        assert hint is not None
        assert "\x1b" not in click.unstyle(hint)
        assert "'srv\\u001B[31mEVIL'" in hint
        assert _HINT_UNRENDERABLE in hint
        assert "mms eject" not in hint

    def test_hint_escapes_unrecognized_kind_label(self):
        """The ``from {label}`` half is tainted too: an unrecognized
        ``origin.source.kind`` falls through to the recorded string verbatim
        (``_origin_cell`` documents that provenance is displayed, not
        validated), so it needs the same escaping as the name."""
        from memtomem_stm.cli.proxy import _remove_eject_hint

        entry = self._imported_entry()
        entry["origin"]["source"]["kind"] = "evil\x1b[1mkind"
        hint = _remove_eject_hint("gh", entry, Path("/tmp/custom.json"))
        assert hint is not None
        assert "from evil\\u001B[1mkind and" in hint
        assert "\x1b[1m" not in hint

    def test_remove_output_carries_no_raw_control_chars(self, runner, config):
        """End-to-end: the whole ``mms remove`` screenful — the ``Note:`` hint,
        and the success line that follows it — is free of raw control
        characters for a hostile config key (#754).

        Uses CR, not an ANSI sequence: ``CliRunner`` captures with color off and
        click strips well-formed SGR on echo, so an ESC-based assertion would
        pass even without the fix. CR survives that stripping and is what
        overwrites the line in a real terminal."""
        self._seed(config, self._imported_entry())
        raw = json.loads(config.read_text(encoding="utf-8"))
        raw["upstream_servers"] = {"bad\rname": raw["upstream_servers"]["gh"]}
        config.write_text(json.dumps(raw), encoding="utf-8")

        result = runner.invoke(cli, ["remove", "bad\rname", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "\r" not in result.output
        assert "'bad\\u000Dname'" in result.output

    def test_confirm_prompt_carries_no_raw_control_chars(self, runner, config):
        """The confirm prompt is the one site where this is more than cosmetic:
        a CR in the name overwrites the rendered ``[y/N]`` the user is
        answering. Driven without ``--yes`` so the prompt actually renders."""
        self._seed(config, self._imported_entry())
        raw = json.loads(config.read_text(encoding="utf-8"))
        raw["upstream_servers"] = {"bad\rname": raw["upstream_servers"]["gh"]}
        config.write_text(json.dumps(raw), encoding="utf-8")

        result = runner.invoke(cli, ["remove", "bad\rname", *_cfg_args(config)], input="n\n")
        assert "\r" not in result.output
        assert "Remove server 'bad\\u000Dname'? [y/N]" in result.output

    def test_hint_names_active_config_not_default(self, runner, config):
        """#746: `mms remove --config <custom>` must render the *custom*
        config in the eject hint — pasting it against the default
        `~/.memtomem/stm_proxy.json` would target the wrong config."""
        self._seed(config, self._imported_entry())
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert self._eject_argv(result.output) == [
            "mms",
            "eject",
            "--config",
            str(config.resolve()),
            "--",
            "gh",
        ]

    def test_hint_config_is_resolved_not_raw(self, runner, config, monkeypatch):
        """#746: the hint renders the *resolved* absolute path, not the raw
        ``--config`` string the user typed — a relative path pasted from a
        different cwd would otherwise resolve elsewhere. Distinguishes
        threading ``resolved`` from threading the raw argument."""
        self._seed(config, self._imported_entry())
        monkeypatch.chdir(config.parent)
        result = runner.invoke(cli, ["remove", "gh", "--yes", "--config", config.name])
        assert result.exit_code == 0
        argv = self._eject_argv(result.output)
        rendered = argv[argv.index("--config") + 1]
        assert rendered == str(config.resolve())
        assert Path(rendered).is_absolute()  # not the relative ``config.name``

    def test_hint_terminator_guards_leading_dash_name(self, runner, config):
        """#746: a leading-dash server name (e.g. ``-f``) would parse as an
        option on paste; the ``--`` terminator precedes the name so
        `mms eject` treats it as a positional. The companion
        ``test_eject_accepts_terminated_leading_dash_name`` proves the
        rendered command actually parses in ``eject``."""
        self._seed(config, self._imported_entry())
        # Rename the seeded server to a leading-dash name.
        data = json.loads(config.read_text(encoding="utf-8"))
        data["upstream_servers"] = {"-f": data["upstream_servers"].pop("gh")}
        config.write_text(json.dumps(data), encoding="utf-8")
        result = runner.invoke(cli, ["remove", "--yes", *_cfg_args(config), "--", "-f"])
        assert result.exit_code == 0, result.output
        argv = self._eject_argv(result.output)
        assert argv[-2:] == ["--", "-f"]

    def test_eject_accepts_terminated_leading_dash_name(self, runner, config):
        """#746: feed the exact ``-- <name>`` shape the hint renders back to
        ``mms eject`` and confirm ``-f`` is parsed as a positional NAME, not
        rejected as an unknown option. Without ``--`` Click exits 2 with
        "No such option: -f"; with it, ``-f`` reaches eject's own logic
        (here a domain error that names ``-f``). ``--dry-run`` keeps it
        read-only."""
        self._seed(config, {"-f": self._imported_entry()})
        result = runner.invoke(cli, ["eject", "--dry-run", *_cfg_args(config), "--", "-f"])
        assert "No such option" not in result.output
        assert "-f" in result.output  # ``-f`` reached eject as the name positional

    def test_hint_shown_and_removal_proceeds_under_yes(self, runner, config):
        self._seed(config, self._imported_entry())
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "registered nowhere" in result.output
        assert self._eject_argv(result.output)[-1] == "gh"
        # The recorded kind resolves to its human label, not the raw kind.
        assert "Claude Code (user)" in result.output
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "gh" not in data["upstream_servers"]

    def test_hint_precedes_confirm_so_decline_keeps_entry(self, runner, config):
        """The point of hinting before the prompt: a TTY user who meant
        'stop proxying, keep the server' can abort and run eject instead."""
        self._seed(config, self._imported_entry())
        result = runner.invoke(cli, ["remove", "gh", *_cfg_args(config)], input="n\n")
        assert result.exit_code != 0
        assert self._eject_argv(result.output)[-1] == "gh"
        data = json.loads(config.read_text(encoding="utf-8"))
        assert "gh" in data["upstream_servers"]

    def test_no_hint_without_origin(self, runner, config):
        self._seed(config, {"prefix": "gh", "transport": "stdio", "command": "npx"})
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "mms eject" not in result.output

    def test_no_hint_when_host_original_remains(self, runner, config):
        """Un-pruned origin → the host still has the direct registration;
        removing the STM entry just stops proxying."""
        self._seed(config, self._imported_entry(pruned=False))
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "mms eject" not in result.output

    def test_no_hint_when_unpruned_duplicate_remains(self, runner, config):
        """A duplicate source that was never pruned still registers the
        server somewhere — removal does not orphan it."""
        self._seed(
            config,
            self._imported_entry(duplicates=[{"kind": "claude-desktop", "pruned": False}]),
        )
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "mms eject" not in result.output

    def test_hint_when_every_source_was_pruned(self, runner, config):
        self._seed(
            config,
            self._imported_entry(duplicates=[{"kind": "claude-desktop", "pruned": True}]),
        )
        result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0
        assert self._eject_argv(result.output)[-1] == "gh"

    def test_json_mode_moves_hint_into_warnings(self, runner, config):
        """In --json mode the orphaning hint moves off stdout into the
        payload's ``warnings`` — same wording, no ANSI codes."""
        self._seed(config, self._imported_entry())
        result = runner.invoke(cli, ["remove", "gh", "--yes", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)  # hint on stdout would corrupt the parse
        assert data["removed"] is True
        assert len(data["warnings"]) == 1
        assert "registered nowhere" in data["warnings"][0]
        assert self._eject_argv(data["warnings"][0])[-1] == "gh"
        assert "\x1b[" not in data["warnings"][0]


# ── End-to-end ───────────────────────────────────────────────────────────


class TestFullFlow:
    def test_add_list_remove_cycle(self, runner, config):
        add_result = runner.invoke(
            cli,
            ["add", "gh", "--prefix", "gh", "--command", "uvx", *_cfg_args(config)],
        )
        assert add_result.exit_code == 0

        list_result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert "gh" in list_result.output

        remove_result = runner.invoke(cli, ["remove", "gh", "--yes", *_cfg_args(config)])
        assert remove_result.exit_code == 0

        final_list = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert "No upstream servers configured" in final_list.output


# ── health command ──────────────────────────────────────────────────────


class TestHealth:
    @pytest.fixture(autouse=True)
    def _isolated_home(self, monkeypatch, tmp_path):
        set_home(monkeypatch, tmp_path / "home")
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", "__missing_ltm__")

    def test_health_no_servers(self, runner, config):
        """Empty config → friendly message, no crash."""
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "No upstream servers configured" in result.output
        assert "Surfacing Bootstrap" in result.output
        assert "feedback tables: missing" in result.output

    def test_health_no_servers_from_invalid_schema_names_cause(self, runner, config):
        """#611: a schema-invalid config is the classic cause of the
        "No upstream servers" symptom on a running server — ``health`` must
        lead with the cause (exit code unchanged)."""
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "a": {"prefix": "dup", "command": "a"},
                        "b": {"prefix": "dup", "command": "b"},
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["config_valid"] is False
        # #1075: value-free, like ``status`` — location and error type only.
        assert data["config_error"] == "1 validation error(s): value_error"
        assert "dup" not in data["config_error"]

    def test_health_warns_on_invalid_schema_text(self, runner, config):
        config.write_text(
            json.dumps({"upstream_servers": {}, "default_max_result_chars": -1}),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "fails validation" in result.output
        assert "No upstream servers configured" in result.output

    def test_health_obs_tools_hint_when_hidden(self, runner, config, monkeypatch):
        """#613: flag off → ``mms health`` surfaces the hint so a user learns
        the env flag that exposes the hidden observability tools."""
        monkeypatch.delenv("MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS", raising=False)
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "8 observability actions hidden" in result.output
        assert "MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS=true" in result.output
        assert "stm_admin" in result.output

    def test_health_obs_tools_hint_absent_when_advertised(self, runner, config, monkeypatch):
        monkeypatch.setenv("MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS", "true")
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "observability actions hidden" not in result.output

    def test_health_json_obs_tools_hidden_key(self, runner, config, monkeypatch):
        monkeypatch.delenv("MEMTOMEM_STM_ADVERTISE_OBSERVABILITY_TOOLS", raising=False)
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["obs_tools_hidden"] is True
        assert "8 observability actions hidden" in data["obs_tools_hint"]

    def test_health_logging_line_stderr_only(self, runner, config, monkeypatch):
        """#612: health always prints where logs go, so users learn the
        file-log option exists even while running stderr-only."""
        monkeypatch.delenv("MEMTOMEM_STM_LOG_FILE", raising=False)
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Logging: stderr only" in result.output
        assert "MEMTOMEM_STM_LOG_FILE" in result.output

    def test_health_logging_line_with_file(self, runner, config, tmp_path, monkeypatch):
        logf = tmp_path / "stm.log"
        monkeypatch.setenv("MEMTOMEM_STM_LOG_FILE", str(logf))
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert f"stderr + file {logf}" in result.output
        assert "rotating" in result.output

    def test_health_json_logging_key(self, runner, config, tmp_path, monkeypatch):
        logf = tmp_path / "stm.log"
        monkeypatch.setenv("MEMTOMEM_STM_LOG_FILE", str(logf))
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        logging_status = json.loads(result.output)["logging"]
        assert logging_status["log_file"] == str(logf)
        assert logging_status["destination"] == "stderr+file"
        assert logging_status["writable"] is True

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_health_logging_line_unwritable_file_names_stderr(
        self, runner, config, tmp_path, monkeypatch
    ):
        """codex review of #612: mms health runs in a separate process and
        cannot see the server's live handler. When the configured log file
        can't be opened, the server degrades to stderr — health must say so,
        not point at a file that receives nothing."""
        locked = tmp_path / "locked"
        locked.mkdir(mode=0o500)
        try:
            monkeypatch.setenv("MEMTOMEM_STM_LOG_FILE", str(locked / "sub" / "stm.log"))
            config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
            result = runner.invoke(cli, ["health", *_cfg_args(config)])
            assert result.exit_code == 0
            assert "stderr only — configured log file" in result.output
            assert "not writable" in result.output
            json_result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
            assert json.loads(json_result.output)["logging"]["writable"] is False
        finally:
            locked.chmod(0o700)

    @staticmethod
    def _record_probed(monkeypatch) -> list[dict]:
        """Stub the probe and record which config each server was probed with."""
        from memtomem_stm.cli import proxy as proxy_mod

        probed: list[dict] = []

        async def fake_probe(cfg, timeout):
            probed.append(cfg)
            return StagedProbeResult(stage=ProbeStage.CONFIGURED, error="stub")

        monkeypatch.setattr(proxy_mod, "_probe_one", fake_probe)
        return probed

    def test_health_probes_env_only_upstream(self, runner, config, monkeypatch):
        """An upstream defined only in the environment is one the running server
        serves, so health probes it — the rule doctor has applied since #831.
        Health used to read the file map alone and print "No upstream servers
        configured." here."""
        probed = self._record_probed(monkeypatch)
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS",
            json.dumps({"envsrv": {"prefix": "envsrv", "command": "env-cmd"}}),
        )
        config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert set(json.loads(result.output)["servers"]) == {"envsrv"}
        assert [cfg["command"] for cfg in probed] == ["env-cmd"]

        text = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert text.exit_code == 0, text.output
        assert "No upstream servers configured" not in text.output
        assert "envsrv" in text.output

    def test_health_probes_env_override_of_file_upstream(self, runner, config, monkeypatch):
        """An env override of one field changes what the server would run, so
        the probe gets the merged entry, not the file's."""
        probed = self._record_probed(monkeypatch)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__fs__COMMAND", "env-cmd")
        config.write_text(
            json.dumps({"upstream_servers": {"fs": {"prefix": "fs", "command": "file-cmd"}}}),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert set(json.loads(result.output)["servers"]) == {"fs"}
        assert [(cfg["prefix"], cfg["command"]) for cfg in probed] == [("fs", "env-cmd")]

    def test_health_probes_file_map_when_runtime_config_is_invalid(
        self, runner, config, monkeypatch
    ):
        """With a startup-invalid environment there is no effective snapshot to
        trust, so health keeps probing the file's servers, as doctor does."""
        probed = self._record_probed(monkeypatch)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", "[]")
        config.write_text(
            json.dumps({"upstream_servers": {"fs": {"prefix": "fs", "command": "file-cmd"}}}),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["config_valid"] is False
        assert set(data["servers"]) == {"fs"}
        assert [cfg["command"] for cfg in probed] == ["file-cmd"]

    def test_health_rechecks_the_snapshot_it_probes(self, runner, config, monkeypatch):
        """Health reads the file before the runtime read. A file edited in between
        can pass the runtime read and fail as the snapshot health probes; that
        snapshot must be reported invalid and the file's servers probed, the way
        doctor handles the same race."""
        from memtomem_stm.cli import proxy as proxy_mod

        probed = self._record_probed(monkeypatch)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__a__COMMAND", "env-cmd")
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "a": {"prefix": "dup", "command": "file-cmd"},
                        "b": {"prefix": "dup", "command": "file-cmd"},
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(
            proxy_mod,
            "_runtime_proxy_read",
            lambda *_args, **_kwargs: proxy_mod._RuntimeProxyRead(None, None, frozenset()),
        )

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["config_valid"] is False
        assert data["config_error"] == "1 validation error(s): value_error"
        assert sorted(cfg["command"] for cfg in probed) == ["file-cmd", "file-cmd"]

    def test_health_json_no_servers(self, runner, config, monkeypatch):
        monkeypatch.delenv("MEMTOMEM_STM_LOG_FILE", raising=False)
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["servers"] == {}
        assert data["config_valid"] is True
        assert data["config_error"] is None
        assert data["logging"]["destination"] == "stderr"
        assert data["surfacing"]["enabled"] is True
        assert data["surfacing"]["feedback_enabled"] is True
        assert data["surfacing"]["feedback_db"]["exists"] is False
        assert data["surfacing"]["feedback_db"]["initialized"] is False
        assert data["surfacing"]["ltm_server"]["connected"] is False

    def test_health_flags_existing_uninitialized_surfacing_db(
        self, runner, config, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "stm_feedback.db"
        db_path.touch()
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH", str(db_path))
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(cli, ["health", *_cfg_args(config)])

        assert result.exit_code == 0
        assert f"feedback db: {db_path.resolve()}" in result.output
        assert "surfacing has not initialized this DB" in result.output

    def test_health_json_flags_existing_uninitialized_surfacing_db(
        self, runner, config, tmp_path, monkeypatch
    ):
        db_path = tmp_path / "stm_feedback.db"
        db_path.touch()
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__FEEDBACK_DB_PATH", str(db_path))
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])

        assert result.exit_code == 0
        data = json.loads(result.output)
        db = data["surfacing"]["feedback_db"]
        assert db["path"] == str(db_path.resolve())
        assert db["exists"] is True
        assert db["initialized"] is False
        assert "surfacing_events" in db["missing_tables"]

    def test_health_surfaces_surfacing_bootstrap_errors(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, **_kw: {
                "enabled": None,
                "feedback_enabled": None,
                "feedback_db": None,
                "error": "bad config",
            },
        )

        text = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert text.exit_code == 0
        assert "ERROR" in text.output
        assert "bad config" in text.output

        as_json = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert as_json.exit_code == 0
        assert json.loads(as_json.output)["surfacing"]["error"] == "bad config"

    def test_health_reports_unreachable_ltm_server(self, runner, config):
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        result = runner.invoke(cli, ["health", *_cfg_args(config)])

        assert result.exit_code == 0
        assert "ltm server: UNREACHABLE" in result.output
        assert "__missing_ltm__ not on PATH" in result.output

    def test_ltm_network_health_uses_url_not_stdio_command(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        captured = {}

        async def fake_probe(transport, command, args, url, headers, timeout, errlog):
            captured.update(
                {
                    "transport": transport,
                    "command": command,
                    "args": args,
                    "url": url,
                    "headers": headers,
                    "timeout": timeout,
                    "errlog": errlog,
                }
            )
            return {"connected": True, "version": "0.3.0-net", "error": None}

        monkeypatch.setattr(proxy_mod, "_probe_ltm_mcp_server", fake_probe)

        status = proxy_mod._ltm_mcp_status(
            SimpleNamespace(
                enabled=True,
                ltm_mcp_transport="sse",
                ltm_mcp_command="__missing_ltm__",
                ltm_mcp_args=[],
                ltm_mcp_url="https://ltm.example/sse",
                ltm_mcp_headers={"Authorization": "Bearer token"},
            ),
            timeout=2,
        )

        assert status["connected"] is True
        assert status["transport"] == "sse"
        assert status["display"] == "https://ltm.example/sse"
        assert captured["transport"] == "sse"
        assert captured["command"] == "__missing_ltm__"
        assert captured["url"] == "https://ltm.example/sse"
        assert captured["headers"] == {"Authorization": "Bearer token"}

    def test_ltm_network_health_redacts_url_credentials(self, monkeypatch):
        # ``status`` feeds both the text lines and the ``--json`` dump, so a
        # basic-auth URL must be redacted in url/display/error — while the
        # probe itself still receives the raw configured URL.
        from memtomem_stm.cli import proxy as proxy_mod

        captured = {}

        async def fake_probe(transport, command, args, url, headers, timeout, errlog):
            captured["url"] = url
            # httpx-style message embedding the full credentialed request URL
            raise ConnectionError(f"Client error '401 Unauthorized' for url '{url}'")

        monkeypatch.setattr(proxy_mod, "_probe_ltm_mcp_server", fake_probe)

        status = proxy_mod._ltm_mcp_status(
            SimpleNamespace(
                enabled=True,
                ltm_mcp_transport="sse",
                ltm_mcp_command="",
                ltm_mcp_args=[],
                ltm_mcp_url="https://alice:s3cret@ltm.example/sse",
                ltm_mcp_headers=None,
            ),
            timeout=2,
        )

        assert captured["url"] == "https://alice:s3cret@ltm.example/sse"  # probe stays raw
        assert status["connected"] is False
        for field in ("url", "display", "error"):
            assert "s3cret" not in str(status[field]), field
        assert status["display"] == "https://***@ltm.example/sse"
        assert "***@ltm.example" in status["error"]

    def test_sse_ltm_probe_timeout_bounds_transport_enter(self, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        captured = {}

        class HangingTransport:
            async def __aenter__(self):
                await asyncio.sleep(60)

            async def __aexit__(self, *_args):
                return None

        def fake_sse_client(url, *, headers=None, timeout=None, sse_read_timeout=None):
            captured.update(
                {
                    "url": url,
                    "headers": headers,
                    "timeout": timeout,
                    "sse_read_timeout": sse_read_timeout,
                }
            )
            return HangingTransport()

        monkeypatch.setattr("mcp.client.sse.sse_client", fake_sse_client)

        with pytest.raises(TimeoutError):
            asyncio.run(
                proxy_mod._probe_ltm_mcp_server(
                    "sse",
                    "",
                    [],
                    "https://ltm.example/sse",
                    {"Authorization": "Bearer token"},
                    0.1,
                    sys.stderr,
                )
            )

        assert captured["url"] == "https://ltm.example/sse"
        assert captured["headers"] == {"Authorization": "Bearer token"}
        assert captured["timeout"] == pytest.approx(0.1, rel=0.1)
        assert captured["sse_read_timeout"] == pytest.approx(0.1, rel=0.1)

    @pytest.mark.parametrize("probe_kind", ["upstream", "ltm"])
    def test_probe_contexts_enter_and_exit_in_caller_task(self, monkeypatch, probe_kind):
        """Transport contexts never cross the Python 3.12 wait_for task boundary.

        The local ``wait_for`` stand-in deliberately creates a child task,
        matching Python 3.12's behavior.  Operation RPCs may run there, but
        MCP transport/session context enter+exit must remain in the probe task.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        record: dict = {}

        class TrackingTransport:
            async def __aenter__(self):
                record["transport_enter_task"] = asyncio.current_task()
                return (object(), object())

            async def __aexit__(self, *_args):
                record["transport_exit_task"] = asyncio.current_task()

        class TrackingSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                record["session_enter_task"] = asyncio.current_task()
                return self

            async def __aexit__(self, *_args):
                record["session_exit_task"] = asyncio.current_task()

            async def initialize(self):
                return None

            async def list_tools(self):
                names = ["mem_search"] if probe_kind == "ltm" else ["tool"]
                return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in names])

        real_wait_for = asyncio.wait_for

        async def task_spawning_wait_for(awaitable, timeout):
            return await real_wait_for(asyncio.create_task(awaitable), timeout)

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda *_a, **_k: TrackingTransport())
        monkeypatch.setattr("mcp.ClientSession", TrackingSession)
        monkeypatch.setattr(proxy_mod.asyncio, "wait_for", task_spawning_wait_for)

        async def run_probe():
            caller = asyncio.current_task()
            if probe_kind == "ltm":
                result = await proxy_mod._probe_ltm_mcp_server(
                    "sse", "", [], "https://ltm.example/sse", None, 2.0, sys.stderr
                )
                assert result["connected"] is True
            else:
                result = await proxy_mod._probe_one(
                    {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"},
                    2.0,
                )
                assert result.connected is True
            return caller

        caller_task = asyncio.run(run_probe())
        assert record["transport_enter_task"] is caller_task
        assert record["transport_exit_task"] is caller_task
        assert record["session_enter_task"] is caller_task
        assert record["session_exit_task"] is caller_task

    @pytest.mark.parametrize("probe_kind", ["upstream", "ltm"])
    def test_short_lived_stdio_probe_exits_without_anyio_warning(self, tmp_path, probe_kind):
        """A real short-lived MCP session shuts down without unraisable noise."""
        import subprocess

        repo_root = Path(__file__).resolve().parents[2]
        isolated = tmp_path / probe_kind
        env = os.environ.copy()
        for key in tuple(env):
            if key.startswith("MEMTOMEM_STM_"):
                env.pop(key)
        for key, dirname in (
            ("HOME", "home"),
            ("XDG_CONFIG_HOME", "xdg-config"),
            ("XDG_CACHE_HOME", "xdg-cache"),
            ("MEMTOMEM_STM_DATA_DIR", "stm-data"),
        ):
            path = isolated / dirname
            path.mkdir(parents=True)
            env[key] = str(path)
        env["FAKE_MEMTOMEM_SERVER"] = str(_FAKE_SERVER)
        env["PROBE_KIND"] = probe_kind
        env["PYTHONWARNINGS"] = "default"

        script = """
import asyncio
import os
import sys

from memtomem_stm.cli.proxy import _probe_ltm_mcp_server, _probe_one


async def main():
    server = os.environ["FAKE_MEMTOMEM_SERVER"]
    if os.environ["PROBE_KIND"] == "ltm":
        result = await _probe_ltm_mcp_server(
            "stdio", sys.executable, [server], "", None, 10.0, sys.stderr
        )
        assert result["connected"] is True, result
    else:
        result = await _probe_one(
            {
                "transport": "stdio",
                "command": sys.executable,
                "args": [server],
                "prefix": "fake",
            },
            10.0,
        )
        assert result.connected is True, result


asyncio.run(main())
"""
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        stderr = proc.stderr
        assert "AnyIO cancel scope" not in stderr
        assert "Attempted to exit" not in stderr
        assert "Exception ignored in" not in stderr
        assert "traceback" not in stderr.lower()

    def test_health_reports_connectable_ltm_server(self, config, monkeypatch):
        """Probe a live MCP child via real subprocess.

        Cannot use ``CliRunner`` here: Click's runner replaces ``sys.stderr``
        with a buffer that has no ``fileno()``, and the MCP stdio client
        forwards that stderr to ``asyncio.create_subprocess_exec`` which needs
        a real file descriptor. Mirrors ``TestAddValidate``'s success-path
        test, which hit the same constraint."""
        import subprocess

        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)
        monkeypatch.setenv(
            "MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS",
            json.dumps([str(_FAKE_SERVER)]),
        )
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "health",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert "ltm server: connectable" in proc.stdout
        line = next(ln for ln in proc.stdout.splitlines() if "ltm server:" in ln)
        # The fake reports ``0.3.0+fake``; the local label is not shown (#1082).
        assert line.endswith(", version 0.3.0)"), line

    def test_health_flags_ltm_server_missing_mem_search(self, config, monkeypatch, tmp_path):
        """An MCP server that initializes but doesn't expose ``mem_search``
        cannot serve any surfacing call — flag it as UNREACHABLE instead of
        falsely advertising ``connectable``.

        Uses real subprocess for the same stderr-fileno reason as the
        connectable test."""
        import subprocess
        import textwrap

        bare_server = tmp_path / "_bare_mcp_server.py"
        bare_server.write_text(
            textwrap.dedent(
                """\
                from mcp.server.mcpserver import MCPServer

                mcp = MCPServer("bare-no-mem-search")

                @mcp.tool()
                async def unrelated_tool() -> str:
                    return "ok"

                if __name__ == "__main__":
                    mcp.run()
                """
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)
        monkeypatch.setenv(
            "MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS",
            json.dumps([str(bare_server)]),
        )
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "health",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert "ltm server: UNREACHABLE" in proc.stdout
        assert "mem_search" in proc.stdout
        assert "ltm server: connectable" not in proc.stdout

    def test_health_ltm_probe_honors_cli_timeout(self, config, monkeypatch, tmp_path):
        """``mms health --timeout N`` must bound the LTM probe at N seconds,
        not at ``surfacing.timeout_seconds``. A stalled LTM command with a
        large surfacing timeout would otherwise pin ``mms health`` past the
        documented per-server bound."""
        import subprocess

        stall_server = tmp_path / "_stall_server.py"
        stall_server.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")

        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)
        monkeypatch.setenv(
            "MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS",
            json.dumps([str(stall_server)]),
        )
        # Surfacing's runtime timeout is set high so the CLI flag is the only
        # thing that can bound the probe — pins the regression.
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS", "30")
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "health",
                "--timeout",
                "1",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert "ltm server: UNREACHABLE" in proc.stdout
        assert "timeout (1s)" in proc.stdout

    def test_health_ltm_probe_shares_timeout_across_phases(self, config, monkeypatch, tmp_path):
        """A server that handshakes + lists tools fast but stalls on
        ``mem_do(action="version")`` must not extend total probe time past
        ``--timeout``. The probe shares one end-to-end budget across
        initialize + list_tools + the optional version call; the version
        call's stall is absorbed and ``connected`` stays true because
        ``mem_search`` connectivity was already proven."""
        import subprocess
        import textwrap
        import time

        stall_version_server = tmp_path / "_stall_version_server.py"
        stall_version_server.write_text(
            textwrap.dedent(
                """\
                import asyncio
                from mcp.server.mcpserver import MCPServer

                mcp = MCPServer("stall-version")

                @mcp.tool()
                async def mem_search(query: str) -> str:
                    return ""

                @mcp.tool()
                async def mem_do(action: str, params: dict | None = None) -> str:
                    if action == "version":
                        await asyncio.sleep(60)
                    return "{}"

                if __name__ == "__main__":
                    mcp.run()
                """
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)
        monkeypatch.setenv(
            "MEMTOMEM_STM_SURFACING__LTM_MCP_ARGS",
            json.dumps([str(stall_version_server)]),
        )
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS", "30")
        config.write_text(json.dumps({"upstream_servers": {}}), encoding="utf-8")

        # ``--timeout 3`` (not 1) gives initialize + list_tools headroom on
        # slow CI runners where Python child startup + FastMCP boot can eat
        # several hundred ms; we still want the version stall to be bounded
        # at ~3s, not 30s.
        start = time.perf_counter()
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from memtomem_stm.cli.proxy import cli; cli()",
                    "health",
                    "--json",
                    "--timeout",
                    "3",
                    "--config",
                    str(config),
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired as exc:
            # Pre-fix this is the canonical regression mode: the version
            # probe gets the full ``TIMEOUT_SECONDS=30`` budget on top of
            # initialize/list_tools, so the outer 20s watchdog trips before
            # ``mms health`` returns.
            raise AssertionError(
                f"LTM probe didn't honor shared budget — outer subprocess "
                f"timed out at {exc.timeout}s (expected ~3s wall time)"
            ) from exc
        elapsed = time.perf_counter() - start

        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        data = json.loads(proc.stdout)
        ltm = data["surfacing"]["ltm_server"]
        # ``mem_search`` connectivity is proven before the version probe
        # runs, so the version stall must not flip the verdict.
        assert ltm["connected"] is True, ltm
        # Version probe was budget-starved → silently dropped, not reported.
        assert ltm["version"] is None, ltm
        # Pre-fix the version probe alone would burn ~30s; post-fix the
        # shared budget caps it near the 3s ``--timeout``. 10s upper bound
        # gives plenty of slack for slow CI without being a no-op check —
        # pre-fix elapsed would actually trip the outer 20s
        # ``subprocess.run`` first (caught above).
        assert elapsed < 10.0, f"shared-budget probe took {elapsed:.2f}s"

    def test_health_missing_config(self, runner, config):
        """Missing file → distinguish from empty-config so a user pointing
        at the wrong path gets a clear hint instead of a silent no-op
        (compounding gap from #221, extended to ``health``)."""
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "Config not found" in result.output
        assert "mms add" in result.output
        assert "No upstream servers configured" not in result.output

    def test_health_json_missing_config(self, runner, config):
        """``health --json`` mirrors ``status --json`` / ``list --json`` for
        missing-config so scripts piping any of the three through the same
        formatter don't have to branch."""
        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["error"] == "config_not_found"
        assert str(config) in data["path"]

    def test_health_unreachable_server(self, runner, config):
        """A server with a nonexistent command → DISCONNECTED."""
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bad",
                            "transport": "stdio",
                            "command": "__nonexistent_cmd_12345__",
                            "args": [],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["health", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "DISCONNECTED" in result.output

    def test_health_json_unreachable(self, runner, config):
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bad",
                            "transport": "stdio",
                            "command": "__nonexistent_cmd_12345__",
                            "args": [],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["health", "--json", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["servers"]["bad"]["connected"] is False
        assert data["servers"]["bad"]["error"]
        assert "surfacing" in data

    @pytest.mark.parametrize("transport", ["sse", "streamable_http"])
    def test_upstream_probe_timeout_bounds_transport_enter(self, monkeypatch, transport):
        """#398 gave ``_probe_ltm_mcp_server`` an end-to-end deadline, but
        the older upstream probe ``_probe_one`` only bounded
        ``initialize()`` — a network upstream hanging on TCP connect
        blocked ``mms health --timeout N`` / ``mms add --validate``
        indefinitely, and no timeout reached the SDK client. Mirrors
        ``test_sse_ltm_probe_timeout_bounds_transport_enter``.

        The two transports carry their budget differently under mcp 2.0: sse
        still takes ``timeout=``/``sse_read_timeout=`` kwargs, while
        streamable-http takes an ``httpx2.Timeout`` on the injected client,
        which is what ``streamable_http_transport`` builds."""
        import time

        from memtomem_stm.cli import proxy as proxy_mod

        captured = {}

        class HangingTransport:
            async def __aenter__(self):
                await asyncio.sleep(8)

            async def __aexit__(self, *_args):
                return None

        if transport == "sse":
            client_path = "mcp.client.sse.sse_client"

            def fake_client(url, *, headers=None, timeout=None, sse_read_timeout=None):
                captured.update(
                    {
                        "url": url,
                        "headers": headers,
                        "timeout": timeout,
                        "sse_read_timeout": sse_read_timeout,
                    }
                )
                return HangingTransport()
        else:
            # Keep ``streamable_http_transport`` REAL and fake only the two
            # SDK calls beneath it — otherwise the test proves nothing about
            # the timeout reaching the httpx2 client, that client being the
            # one handed to the transport, or the teardown order.
            class FakeAsyncClient:
                def __init__(self, headers, timeout):
                    self.headers = headers or {}
                    self.timeout = timeout
                    self.closed = False

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_args):
                    self.closed = True
                    return None

            def fake_create_client(headers=None, timeout=None, auth=None):
                client = FakeAsyncClient(headers, timeout)
                captured["client"] = client
                return client

            def fake_client(url, *, http_client=None, terminate_on_close=True):
                # Every leg of the httpx2 timeout carries the probe budget,
                # which is what the old ``timeout=``/``sse_read_timeout=``
                # pair expressed.
                captured.update(
                    {
                        "url": url,
                        "headers": dict(http_client.headers),
                        "timeout": http_client.timeout.connect,
                        "sse_read_timeout": http_client.timeout.read,
                        "same_client": http_client is captured.get("client"),
                        # The wrapper must not have closed the client before
                        # handing it to the transport.
                        "client_open_at_transport_enter": not http_client.closed,
                    }
                )
                return HangingTransport()

            monkeypatch.setattr(
                "memtomem_stm.utils.mcp_transport.create_mcp_http_client", fake_create_client
            )
            monkeypatch.setattr(
                "memtomem_stm.utils.mcp_transport.streamable_http_client", fake_client
            )

        if transport == "sse":
            monkeypatch.setattr(client_path, fake_client)

        cfg = {
            "transport": transport,
            "url": "https://up.example/mcp",
            "prefix": "up",
            "headers": {"X-Api-Key": "k"},
        }
        start = time.monotonic()
        result = asyncio.run(proxy_mod._probe_one(cfg, 0.1))
        elapsed = time.monotonic() - start
        assert elapsed < 5.0, f"transport-enter stall ran {elapsed:.2f}s past the 0.1s budget"
        assert result.connected is False
        assert result.error == "timeout (0.1s)"
        assert result.stage is ProbeStage.CONFIGURED
        assert captured["url"] == "https://up.example/mcp"
        assert captured["headers"] == {"X-Api-Key": "k"}
        assert captured["timeout"] == pytest.approx(0.1, rel=0.1)
        assert captured["sse_read_timeout"] == pytest.approx(0.1, rel=0.1)
        if transport == "streamable_http":
            # The client the wrapper built is the one the SDK transport got,
            # it was open at hand-over, and the wrapper still closed it on the
            # way out even though the budget cancelled the transport enter.
            assert captured["same_client"] is True
            assert captured["client_open_at_transport_enter"] is True
            assert captured["client"].closed is True

    def test_upstream_probe_timeout_bounds_list_tools(self, monkeypatch):
        """An upstream that connects and initializes fine but stalls on
        ``tools/list`` must also resolve within the probe budget — this
        phase was previously unbounded so ``_safe_probe``'s
        ``asyncio.TimeoutError`` classification could never fire for it."""
        import time

        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                return None

            async def list_tools(self):
                await asyncio.sleep(8)

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr("mcp.ClientSession", FakeSession)

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}
        start = time.monotonic()
        result = asyncio.run(proxy_mod._probe_one(cfg, 0.1))
        elapsed = time.monotonic() - start
        assert elapsed < 5.0, f"list_tools stall ran {elapsed:.2f}s past the 0.1s budget"
        assert result.connected is False
        assert result.error == "timeout (0.1s)"
        # Connect and initialize completed — the stall was in discovery.
        assert result.stage is ProbeStage.MCP_INITIALIZED
        assert result.failed_stage is ProbeStage.TOOLS_DISCOVERED

    def test_safe_probe_classifies_deadline_timeout(self, monkeypatch):
        """The end-to-end deadline surfaces through ``_probe_servers`` as
        the same ``timeout (Ns)`` classification the initialize-phase
        timeout already gets — DISCONNECTED with a clear cause, not a
        hang or an unwrapped traceback."""
        from memtomem_stm.cli import proxy as proxy_mod

        class HangingTransport:
            async def __aenter__(self):
                await asyncio.sleep(8)

            async def __aexit__(self, *_args):
                return None

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: HangingTransport())

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}
        results = asyncio.run(proxy_mod._probe_servers({"up": cfg}, 0.1))
        assert results["up"].connected is False
        assert results["up"].error == "timeout (0.1s)"
        assert results["up"].stage is ProbeStage.CONFIGURED

    @pytest.mark.parametrize(
        "description, overrides, expected",
        [
            # Stripped, because whitespace is not text the client can read.
            ("  Hello world  ", None, 11),
            # An override replaces upstream text on the advertisement path too.
            ("  Hello world  ", {"t1": {"description_override": "Custom"}}, 6),
            # No text anywhere falls back to the prefixed name (#922).
            ("", None, len("up__t1")),
            # The raw config may not satisfy the schema; the probe must not die
            # on it, and must read no override out of it.
            ("Hello world", "junk", 11),
            ("Hello world", {"t1": {"description_override": 7}}, 11),
        ],
    )
    def test_probe_collects_description_lengths_not_text(
        self, monkeypatch, description, overrides, expected
    ):
        """#1015: doctor sizes the description cap from what the probe saw.

        Lengths only — the probe result feeds a report, so it must not become a
        carrier for upstream description text.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                return None

            async def list_tools(self):
                return SimpleNamespace(
                    tools=[SimpleNamespace(name="t1", description=description, input_schema={"type": "object", "description": "private schema prose"})]
                )

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr("mcp.ClientSession", FakeSession)

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}
        if overrides is not None:
            cfg["tool_overrides"] = overrides
        result = asyncio.run(proxy_mod._probe_one(cfg, 5.0))

        assert result.connected is True
        assert result.description_chars == (("t1", expected),)
        assert result.schema_description_tools == ("t1",)
        assert "private schema prose" not in json.dumps(result.as_dict())
        assert "Hello" not in json.dumps(result.as_dict())

    def test_probe_survives_tools_without_a_description_attribute(self, monkeypatch):
        """An SDK tool object need not carry ``description``; reading it must
        not turn discovery into an MCP-stage failure."""
        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                return None

            async def list_tools(self):
                return SimpleNamespace(tools=[SimpleNamespace(name="t1")])

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr("mcp.ClientSession", FakeSession)

        result = asyncio.run(
            proxy_mod._probe_one(
                {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}, 5.0
            )
        )
        assert result.connected is True
        assert result.description_chars == (("t1", len("up__t1")),)

    @staticmethod
    def _fake_session_cls(*, init_exc: Exception | None = None, tools_exc: Exception | None = None):
        """ClientSession stand-in that fails at a chosen probe phase."""

        class FakeTool:
            name = "t1"

        class FakeSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                if init_exc is not None:
                    raise init_exc

            async def list_tools(self):
                if tools_exc is not None:
                    raise tools_exc
                return SimpleNamespace(tools=[FakeTool()])

        return FakeSession

    def test_probe_stage_progression(self, monkeypatch):
        """``_probe_one`` records the last phase that completed — the whole
        point of the staged refactor (⑧): a user must be able to tell
        transport failure / handshake failure / discovery failure apart."""
        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}

        # Transport enter fails → nothing beyond CONFIGURED.
        class BrokenTransport:
            async def __aenter__(self):
                raise ConnectionRefusedError("connection refused")

            async def __aexit__(self, *_args):
                return None

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: BrokenTransport())
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.stage is ProbeStage.CONFIGURED
        assert result.failed_stage is ProbeStage.TRANSPORT_CONNECTED
        assert result.connected is False

        # initialize() fails → TRANSPORT_CONNECTED reached.
        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr(
            "mcp.ClientSession", self._fake_session_cls(init_exc=RuntimeError("bad handshake"))
        )
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.stage is ProbeStage.TRANSPORT_CONNECTED
        assert result.failed_stage is ProbeStage.MCP_INITIALIZED
        # By type, never the message (#1079).
        assert result.error == "RuntimeError"

        # list_tools() fails → MCP_INITIALIZED reached.
        monkeypatch.setattr(
            "mcp.ClientSession", self._fake_session_cls(tools_exc=RuntimeError("no tools rpc"))
        )
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.stage is ProbeStage.MCP_INITIALIZED
        assert result.failed_stage is ProbeStage.TOOLS_DISCOVERED

        # Full success → TOOLS_DISCOVERED, tool count carried.
        monkeypatch.setattr("mcp.ClientSession", self._fake_session_cls())
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.stage is ProbeStage.TOOLS_DISCOVERED
        assert result.connected is True
        assert result.tools == 1
        assert result.failed_stage is None

    def test_malformed_tool_result_is_classified_not_swallowed(self, monkeypatch):
        """A failure while *processing* the tools/list result (before the
        stage advances to TOOLS_DISCOVERED) must be reported as a discovery
        failure — not mistaken for post-discovery teardown noise and
        returned as a false success."""
        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        class BadResultSession:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def initialize(self):
                return None

            async def list_tools(self):
                # Result object missing ``.tools`` → AttributeError while
                # counting, after list_tools itself returned.
                return SimpleNamespace()

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr("mcp.ClientSession", BadResultSession)

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.connected is False
        assert result.stage is ProbeStage.MCP_INITIALIZED
        assert result.failed_stage is ProbeStage.TOOLS_DISCOVERED
        assert result.error

    def test_short_secret_values_do_not_corrupt_error_text(self):
        """A trivially short header/env value ("k") must not be redacted —
        redacting it globally would mangle ordinary words ("link") in the
        error. Only meaningfully long secrets are scrubbed. Probe errors no
        longer carry messages (#1079), so this pins the backstop sanitizer
        directly."""
        from memtomem_stm.cli import proxy as proxy_mod

        cfg = {
            "transport": "sse",
            "url": "https://up.example/sse",
            "prefix": "up",
            "headers": {"X-Api-Key": "k"},
        }
        # "k" (< 4 chars) is not treated as a secret, so "link" stays intact.
        assert proxy_mod._sanitize_probe_error("network link down", cfg) == "network link down"

    def test_teardown_error_after_discovery_reports_success(self, monkeypatch):
        """A failure raised while *leaving* the transport/session context —
        anyio commonly re-raises a background-task error from ``__aexit__`` —
        after tools/list already succeeded is cleanup noise, not a probe
        failure. The probe got the tool list, so it must report connected."""
        from memtomem_stm.cli import proxy as proxy_mod

        class TransportRaisingOnExit:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                # Mirrors an anyio TaskGroup surfacing a background error at
                # scope exit, after the useful work already completed.
                raise RuntimeError("cancel scope teardown error")

        monkeypatch.setattr(
            "mcp.client.sse.sse_client", lambda url, **_kw: TransportRaisingOnExit()
        )
        monkeypatch.setattr("mcp.ClientSession", self._fake_session_cls())

        cfg = {"transport": "sse", "url": "https://up.example/sse", "prefix": "up"}
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        assert result.connected is True
        assert result.stage is ProbeStage.TOOLS_DISCOVERED
        assert result.error is None
        assert result.tools == 1

    def test_probe_error_that_echoes_a_header_value_is_not_rendered(self, monkeypatch):
        """A probe exception that echoes a configured header value (401
        bodies do) must not reach ``health`` output: since #1079 the probe
        stores the exception's type, never its message."""
        from memtomem_stm.cli import proxy as proxy_mod

        class FakeTransport:
            async def __aenter__(self):
                return (object(), object())

            async def __aexit__(self, *_args):
                return None

        monkeypatch.setattr("mcp.client.sse.sse_client", lambda url, **_kw: FakeTransport())
        monkeypatch.setattr(
            "mcp.ClientSession",
            self._fake_session_cls(
                init_exc=RuntimeError("401 Unauthorized: Bearer sekrit-token-123")
            ),
        )
        cfg = {
            "transport": "sse",
            "url": "https://up.example/sse",
            "prefix": "up",
            "headers": {"Authorization": "Bearer sekrit-token-123"},
        }
        result = asyncio.run(proxy_mod._probe_one(cfg, 2))
        # The message is not rendered at all (#1079), so nothing it quotes can
        # reach health output.
        assert result.error == "RuntimeError"

    def test_health_output_sanitizes_probe_error_text_and_json(self, runner, config, monkeypatch):
        """End-to-end: the sanitized probe error is what ``mms health``
        renders — the raw header value never appears in text or ``--json``
        output (ratified ⑧ regression: raw token never in output)."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "api": {
                            "prefix": "api",
                            "transport": "sse",
                            "url": "https://up.example/sse",
                            "headers": {"Authorization": "Bearer sekrit-token-123"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "api": StagedProbeResult(
                    stage=ProbeStage.TRANSPORT_CONNECTED,
                    transport="sse",
                    error="401 Unauthorized: Bearer <REDACTED>",
                )
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "sekrit-token-123" not in result.output
        assert "<REDACTED>" in result.output
        assert "last successful stage: transport connected" in result.output

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "sekrit-token-123" not in result.output
        data = json.loads(result.output)
        assert data["servers"]["api"]["stage"] == "transport_connected"
        assert data["servers"]["api"]["failed_stage"] == "mcp_initialized"

    def test_health_json_keeps_legacy_probe_keys(self, runner, config, monkeypatch):
        """``health --json`` server entries stay backward-compatible: the
        pre-staged keys keep their shapes and ``stage``/``failed_stage``/
        ``transport`` are additive (⑧)."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {"upstream_servers": {"ok": {"prefix": "ok", "transport": "stdio", "command": "x"}}}
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {"ok": _probe_ok(tools=3)}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        entry = json.loads(result.output)["servers"]["ok"]
        assert entry["connected"] is True
        assert entry["tools"] == 3
        assert entry["overflowing"] == []
        assert entry["error"] is None
        assert entry["stage"] == "tools_discovered"
        assert entry["failed_stage"] is None
        assert entry["transport"] == "stdio"

    def test_health_error_unwraps_taskgroup_wrapper(self, runner, config):
        """Probe failures inside an anyio TaskGroup are wrapped as
        ``BaseExceptionGroup`` and stringify as ``unhandled errors in a
        TaskGroup (N sub-exception)`` — useless to a user. The CLI must
        unwrap to the leaf cause.

        Repro path: an upstream that starts cleanly (so ``stdio_client``
        opens its TaskGroup) but doesn't speak JSON-RPC. ``echo`` exits
        immediately, so the SDK detects ``Connection closed`` inside the
        group. Bare ``__nonexistent_cmd__`` fails earlier (``OSError``
        before the group opens) and so doesn't exercise this path.
        """
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "echo": {
                            "prefix": "echo",
                            "transport": "stdio",
                            "command": "echo",
                            "args": ["hello"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["health", "--json", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        err = data["servers"]["echo"]["error"]
        # The wrapper string was the symptom — explicitly assert it doesn't
        # leak through. Any non-trivial leaf message is fine.
        assert "TaskGroup" not in err
        assert "sub-exception" not in err
        assert err  # must be non-empty

    def test_health_json_stderr_not_polluted_by_sdk_logs(self, runner, config):
        """The MCP SDK calls ``logger.exception(...)`` on parse failures,
        which dumps multi-line tracebacks to stderr. For ``health --json``
        callers piping into ``jq`` / similar, that noise is just garbage
        sharing the pipe — silence it for the duration of the probe.
        """
        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "echo": {
                            "prefix": "echo",
                            "transport": "stdio",
                            "command": "echo",
                            "args": ["hello"],
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        # ``mix_stderr=False`` was removed in click 8.2 — instead, capture
        # stderr explicitly via ``CliRunner(catch_exceptions=False)`` plus
        # ``invoke``'s default behavior of teeing stderr into ``output``.
        # We assert on the JSON body parse-cleanly: any stderr noise that
        # was joined into stdout would break ``json.loads``.
        result = runner.invoke(cli, ["health", "--json", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 0
        # If logger.exception had fired into the same stream, this would
        # raise ``json.JSONDecodeError`` because the traceback prefix
        # corrupts the JSON document.
        data = json.loads(result.output)
        assert data["servers"]["echo"]["connected"] is False

    def test_names_flag_lists_overflowing_tools(self, runner, config, monkeypatch):
        """``mms health --names`` reports any upstream tool that would be
        silently dropped by clients due to the 64-char overflow (#261).
        Without ``--names`` the report stays compact."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "docs": {
                            "prefix": "docs_langchain",
                            "transport": "streamable_http",
                            "url": "https://example/mcp",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "docs": _probe_ok(
                    tools=2, overflowing=("query_docs_filesystem_docs_by_lang_chain",)
                )
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        # Without --names: silent on overflow.
        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "connected" in result.output
        assert "overflow:" not in result.output.lower()

        # With --names: the offending tool is named.
        result = runner.invoke(cli, ["health", "--names", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "overflow" in result.output.lower()
        assert "query_docs_filesystem_docs_by_lang_chain" in result.output

    def test_refused_tool_names_are_counted_without_names_flag(
        self, runner, config, monkeypatch
    ):
        """#1090: tools named outside the MCP grammar are not proxied. The
        count is part of the plain report (an operator should not need a flag
        to learn why a tool is missing), in text and in ``--json``."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "docs": {"prefix": "docs", "transport": "stdio", "command": "x"}
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "docs": StagedProbeResult(
                    stage=ProbeStage.TOOLS_DISCOVERED, tools=0, nonconforming_tools=2
                )
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", *_cfg_args(config)])
        assert result.exit_code == 0
        assert (
            "docs: connected (0 tools; 2 more not proxied: name outside the MCP "
            "tool-name grammar)"
        ) in result.output

        result = runner.invoke(cli, ["health", "--json", *_cfg_args(config)])
        payload = json.loads(result.output)
        assert payload["servers"]["docs"]["tools"] == 0
        assert payload["servers"]["docs"]["nonconforming_tools"] == 2

    def test_names_flag_says_all_fit_when_clean(self, runner, config, monkeypatch):
        """When no tool overflows, ``--names`` confirms positively (lets
        the user distinguish 'clean check ran' from 'flag was a no-op')."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "ok": {
                            "prefix": "ok",
                            "transport": "stdio",
                            "command": "x",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {"ok": _probe_ok(tools=3)}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", "--names", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "all tool names fit" in result.output

    def test_names_flag_json_includes_overflowing_array(self, runner, config, monkeypatch):
        """``--json`` already exposes the per-server probe shape; the
        new ``overflowing`` field has to round-trip cleanly so callers
        scripting ``mms health --json --names`` can grep without parsing
        prose."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "docs": {
                            "prefix": "docs_langchain",
                            "transport": "streamable_http",
                            "url": "https://example/mcp",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "docs": _probe_ok(
                    tools=2, overflowing=("query_docs_filesystem_docs_by_lang_chain",)
                )
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", "--json", "--names", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["servers"]["docs"]["overflowing"] == [
            "query_docs_filesystem_docs_by_lang_chain"
        ]
        # ``--json`` must stay schema-stable — these fields are documented as
        # part of the health contract.
        assert data["servers"]["docs"]["connected"] is True
        assert data["servers"]["docs"]["tools"] == 2

    def test_upstream_advertised_values_render_display_escaped(self, runner, config, monkeypatch):
        """The overflow list and the probe error carry values chosen by the
        *upstream server*, not by whoever wrote this config (#755): tool
        names come straight off ``tools/list``, and the error is the
        connect failure's text. A CR in either would overwrite the line the
        terminal just drew, so both render escaped — while ``--json``, whose
        consumer decodes rather than displays, keeps them raw."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "upstream_servers": {
                        "docs": {"prefix": "d", "transport": "stdio", "command": "x"},
                        "down": {"prefix": "n", "transport": "stdio", "command": "y"},
                    }
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "docs": _probe_ok(tools=1, overflowing=("evil\rtool",)),
                "down": StagedProbeResult(
                    stage=ProbeStage.CONFIGURED, error="connect failed\rFAKE ok"
                ),
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["health", "--names", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "evil\\u000Dtool" in result.output
        assert "connect failed\\u000DFAKE ok" in result.output
        assert "\r" not in result.output

        result = runner.invoke(cli, ["health", "--names", "--json", *_cfg_args(config)])
        data = json.loads(result.output)
        assert data["servers"]["docs"]["overflowing"] == ["evil\rtool"]
        assert data["servers"]["down"]["error"] == "connect failed\rFAKE ok"


# ── doctor command ──────────────────────────────────────────────────────


class TestDoctor:
    """``mms doctor`` — read-only staged diagnostics (⑧).

    Contract: any FAIL → exit 1, WARN-only → exit 0 (doctor passing is the
    quickstart success gate, so it must be scriptable); LTM problems are
    never FAIL — LTM is optional and only surfacing depends on it.
    """

    @pytest.fixture(autouse=True)
    def _isolated_home(self, monkeypatch, tmp_path):
        set_home(monkeypatch, tmp_path / "home")
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", "__missing_ltm__")
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.chdir(project)
        (project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"memtomem-stm": {"command": "memtomem-stm"}}}),
            encoding="utf-8",
        )

    @staticmethod
    def _healthy_config(config, *, strict_cache: bool = True) -> None:
        # "enabled": True mirrors what `mms init` writes — without it the
        # proxy_enabled check FAILs (#831), which is a different scenario
        # than "healthy".
        data = {
            "enabled": True,
            "upstream_servers": {"fake": {"prefix": "fk", "transport": "stdio", "command": "x"}},
        }
        if strict_cache:
            data["cache"] = {"tool_annotation_policy": "strict"}
        config.write_text(json.dumps(data), encoding="utf-8")

    def test_config_flag_reaches_stmconfig_backed_checks(self, runner, config, monkeypatch):
        """#839: ``--config`` must steer the STMConfig-backed checks too.

        A per-field env override of a server the FLAG's file declares used to
        fail the bare ``STMConfig()`` behind the ``ltm server`` check, because
        that construction resolved the DEFAULT config path (which declares no
        such server) — misattributing a config error to a subtree the check
        does not read, while ``config schema`` (which merges the flag's file
        itself) passed.
        """
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        schema_check = self._check_by_id(result, "config_schema")
        assert schema_check is not None and schema_check["status"] == "PASS", result.output
        ltm_check = self._check_by_id(result, "ltm")
        assert ltm_check is not None
        # Positive control: the expected cause (the fixture's unreachable LTM
        # command) still renders — the check ran, it just isn't misattributed.
        assert "validation error" not in ltm_check["detail"], ltm_check["detail"]
        assert "Field required" not in ltm_check["detail"], ltm_check["detail"]

    def test_no_flag_honors_env_config_path(self, runner, tmp_path, monkeypatch):
        """#848: with no ``--config`` typed, the file-loading checks must read
        the env-named file. Before the fix they read the Click default (absent
        here) and FAILed ``config_file`` while the STMConfig-backed checks
        honored the env var — one doctor run, two files."""
        self._stub_probe(monkeypatch)
        env_config = tmp_path / "env_config.json"
        self._healthy_config(env_config)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(env_config))

        result = runner.invoke(cli, ["doctor", "--json"])

        file_check = self._check_by_id(result, "config_file")
        assert file_check is not None and file_check["status"] == "PASS", result.output
        assert str(env_config.resolve()) in file_check["detail"]
        schema_check = self._check_by_id(result, "config_schema")
        assert schema_check is not None and schema_check["status"] == "PASS", result.output

    def test_config_file_check_names_its_source(self, runner, config, tmp_path, monkeypatch):
        """The ``config_file`` detail names which source picked the file, so a
        doctor transcript is unambiguous about what was actually checked."""
        self._stub_probe(monkeypatch)
        self._healthy_config(config)

        flagged = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert "(from --config)" in self._check_by_id(flagged, "config_file")["detail"]

        env_config = tmp_path / "env_config.json"
        self._healthy_config(env_config)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(env_config))
        via_env = runner.invoke(cli, ["doctor", "--json"])
        assert (
            "(from MEMTOMEM_STM_PROXY__CONFIG_PATH)"
            in (self._check_by_id(via_env, "config_file")["detail"])
        )

        monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH")
        defaulted = runner.invoke(cli, ["doctor", "--json"])
        default_check = self._check_by_id(defaulted, "config_file")
        # The isolated HOME has no default file — the source suffix must
        # render on the FAIL branch too.
        assert default_check["status"] == "FAIL"
        assert "(default)" in default_check["detail"]

    def test_env_overrides_check_warns_on_a_broken_bare_construction(
        self, runner, config, monkeypatch
    ):
        """#847 observability: the ``env_overrides`` check constructs a bare
        ``STMConfig()`` under the ambient env — exactly what the hook and the
        daemon see (deliberately NOT ``--config``-injected). A proxy-subtree
        break WARNs (never FAIL: the flag-driven proxy may be fully healthy)
        and names the implicated var."""
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        # Per-field override of a server only the FLAG's file declares: the
        # --config-injected checks complete it from that file (#838/#846), so
        # every numbered check stays healthy — but the bare construction
        # resolves the (absent) default path and fails. Exactly the hook's
        # and the daemon's view.
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        env_check = self._check_by_id(result, "env_overrides")
        assert env_check is not None, result.output
        assert env_check["status"] == "WARN"
        assert "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND" in env_check["detail"]
        # Proxy-only (#847): the hook and the daemon run with proxy defaults,
        # so the row says that rather than "cannot start".
        assert "proxy settings at defaults" in env_check["detail"]
        assert "hook metrics are not recorded" in env_check["detail"]
        assert "cannot start" not in env_check["detail"]
        assert result.exit_code == 0, result.output  # WARN-only never exits 1

    def test_env_overrides_check_keeps_the_failure_text_for_a_non_proxy_break(
        self, runner, config, monkeypatch
    ):
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")
        monkeypatch.setenv("MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS", "nope")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        env_check = self._check_by_id(result, "env_overrides")
        assert env_check is not None, result.output
        assert env_check["status"] == "WARN"
        assert "the daemon cannot start" in env_check["detail"]
        assert "proxy settings at defaults" not in env_check["detail"]

    @pytest.mark.parametrize(
        ("var", "recovered"),
        [
            pytest.param("MEMTOMEM_STM_PROXY", True, id="proxy_payload"),
            pytest.param("MEMTOMEM_STM_HOOK", False, id="non_proxy_payload"),
        ],
    )
    def test_env_overrides_blank_hint_still_names_a_target(
        self, runner, config, monkeypatch, var, recovered
    ):
        """An undecodable payload is a ``SettingsError``, whose hint is blank
        by design, so "the variable(s) named above" would point at nothing.
        The recovered branch names the proxy variables; the other one stays
        generic, since a blank hint also comes from a non-proxy payload."""
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        monkeypatch.setenv(var, "{")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        env_check = self._check_by_id(result, "env_overrides")
        assert env_check is not None, result.output
        assert env_check["status"] == "WARN"
        action = env_check["next_action"]
        assert "named above" not in action
        assert "{" not in env_check["detail"] + action  # never the value
        if recovered:
            assert "MEMTOMEM_STM_PROXY" in action
            assert "proxy settings at defaults" in env_check["detail"]
        else:
            assert "MEMTOMEM_STM_PROXY" not in action
            assert "MEMTOMEM_STM_*" in action

    def test_env_overrides_check_passes_on_a_healthy_env(self, runner, config, monkeypatch):
        self._stub_probe(monkeypatch)
        self._healthy_config(config)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        env_check = self._check_by_id(result, "env_overrides")
        assert env_check is not None, result.output
        assert env_check["status"] == "PASS"

    def test_healthy_config_warn_only_exits_zero(self, runner, config, monkeypatch):
        """정상 scenario: all checks PASS except the expected LTM WARN —
        WARN-only must exit 0 or a fresh install without a memtomem server
        could never pass the quickstart gate."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "upstream: fake" in result.output
        assert "2 tool(s)" in result.output
        assert "Summary: 0 FAIL, 1 WARN," in result.output

    @staticmethod
    def _stub_probe(monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

    @staticmethod
    def _check_by_id(result, check_id):
        payload = json.loads(result.output)
        return next((c for c in payload["checks"] if c["id"] == check_id), None)

    def test_tuning_row_names_the_window_mms_tune_reads(self, runner, config, monkeypatch):
        """The row counts retained rows; ``mms tune`` reads a window by default.

        The hours come from the ``--since-hours`` option itself, so the text
        cannot drift from the command it sends the reader to.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        monkeypatch.setattr(
            proxy_mod,
            "_tuning_readiness",
            lambda data: {
                "available": True,
                "ready": True,
                "sample_threshold": 5,
                "tools": [{"server": "docs", "tool": "search", "calls": 7}],
            },
        )
        (option,) = [p for p in proxy_mod.tune.params if p.name == "since_hours"]

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        row = self._check_by_id(result, "tuning")
        assert row["status"] == "PASS"
        assert row["detail"] == (
            "1 tool(s) have at least 5 retained samples; `mms tune` previews the last "
            f"{option.default:g}h (a larger --since-hours widens it)"
        )
        assert option.default == 24.0
        assert row["next_action"].startswith("mms tune ")

    def test_tuning_row_counts_the_database_the_environment_names(
        self, runner, config, tmp_path, monkeypatch
    ):
        """The row read the database the file names; ``mms tune`` reads the
        one named once the environment is applied (#1863)."""
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        full = TestStatus._metrics_db(tmp_path / "full.db", 6)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__METRICS__DB_PATH", str(full))

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        row = self._check_by_id(result, "tuning")
        assert row["detail"].startswith("1 tool(s) have at least 5 retained samples")

    @pytest.mark.parametrize(
        "variable, value",
        [
            ("MEMTOMEM_STM_PROXY__METRICS__MAX_HISTORY", "0"),
            # Outside the proxy block: the server does not start, though
            # ``mms tune`` would still read the database.
            ("MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS", "nope"),
        ],
    )
    def test_tuning_row_says_not_checked_without_a_runtime_config(
        self, runner, config, tmp_path, monkeypatch, variable, value
    ):
        """With samples in the database the row said none were recorded yet."""
        self._stub_probe(monkeypatch)
        self._healthy_config(config)
        full = TestStatus._metrics_db(tmp_path / "full.db", 6)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__METRICS__DB_PATH", str(full))
        monkeypatch.setenv(variable, value)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])

        assert self._check_by_id(result, "config_schema")["status"] == "FAIL"
        row = self._check_by_id(result, "tuning")
        assert (row["status"], row["detail"]) == (
            "PASS",
            "not checked: the runtime configuration is unavailable",
        )

    def test_description_budget_warns_from_probe_lengths(self, runner, config, monkeypatch):
        """#1015: the cap is enforced but silent — doctor has to say it bit.

        The lengths come off the staged probe the run already made, so the
        advisory costs no extra upstream round-trip.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {
                n: _probe_ok(tools=2, description_chars=(("search", 5000), ("ls", 10)))
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {
                            "prefix": "fk",
                            "transport": "stdio",
                            "command": "x",
                            "max_description_chars": 100,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "description_budget:fake")
        assert check is not None
        assert check["status"] == "WARN"
        assert "1 of 2 discovered descriptions exceed the text budget" in check["detail"]
        assert "upstream_servers.fake" in check["next_action"]
        assert str(config) in check["next_action"]
        assert "restart" in check["next_action"]
        # Advisory only: a WARN-only run still exits 0.
        assert result.exit_code == 0, result.output

    def test_upstream_with_refused_tool_names_warns_by_count(self, runner, config, monkeypatch):
        """#1090: tools named outside the MCP grammar are not proxied. Doctor
        is where an operator looks for a missing tool, so a reachable upstream
        that lists some WARNs (exit 0) and gives the count, never a name."""
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {
                n: StagedProbeResult(
                    stage=ProbeStage.TOOLS_DISCOVERED, tools=1, nonconforming_tools=3
                )
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        self._healthy_config(config)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "upstream:fake")
        assert check is not None
        assert check["status"] == "WARN"
        assert check["detail"] == (
            "1 tool(s); 3 more not proxied: name outside the MCP tool-name grammar"
        )
        assert check["next_action"]
        payload = json.loads(result.output)
        assert payload["servers"]["fake"]["nonconforming_tools"] == 3
        assert payload["servers"]["fake"]["tools"] == 1
        assert result.exit_code == 0, result.output

    def test_upstream_whose_every_tool_is_refused_still_warns_by_count(
        self, runner, config, monkeypatch
    ):
        """#1090: zero conforming tools is not "advertises nothing" — the
        upstream listed tools and the proxy refused all of them."""
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {
                n: StagedProbeResult(
                    stage=ProbeStage.TOOLS_DISCOVERED, tools=0, nonconforming_tools=2
                )
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        self._healthy_config(config)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "upstream:fake")
        assert check is not None
        assert check["status"] == "WARN"
        assert check["detail"] == (
            "0 tool(s); 2 more not proxied: name outside the MCP tool-name grammar"
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert "2 more not proxied: name outside the MCP tool-name grammar" in result.output

    def test_description_budget_passes_by_default_without_leaking_text(
        self, runner, config, monkeypatch
    ):
        """Lengths inform the check; the probe payload keeps its documented shape."""
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=1, description_chars=(("search", 300),)) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        self._healthy_config(config)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "description_budget:fake")
        assert check is not None
        assert check["status"] == "PASS"
        assert check["next_action"] is None
        # A PASS is the verdict, the levels and one clause of scope.
        assert check["detail"] == (
            "all 1 assessed descriptions fit whole (longest 300 chars); "
            "cap 4000 = min(server 4000 (default), global 4000 (default)); "
            "as of the next start; exposure filtering and any host-side cut are not measured"
        )
        payload = json.loads(result.output)
        assert set(payload["servers"]["fake"]) == {
            "connected",
            "tools",
            "nonconforming_tools",
            "overflowing",
            "error",
            "stage",
            "failed_stage",
            "transport",
        }

    def test_unset_enabled_with_upstreams_fails(self, runner, config, monkeypatch):
        """#831: the upstream probes pass while the proxy advertises none of
        them, so doctor must not report a clean run. An omitted `enabled` is
        the silent-default trap — FAIL so the quickstart gate exits 1."""
        self._stub_probe(monkeypatch)
        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1, result.output
        assert "proxy enabled" in result.output
        # The misleading half of #831 still renders — the point is that the
        # report no longer *ends* clean.
        assert "upstream: fake" in result.output

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "proxy_enabled")
        assert check is not None
        assert check["status"] == "FAIL"
        assert '"enabled" is unset' in check["detail"]
        assert '"enabled": true' in check["next_action"]

    def test_explicit_disabled_with_upstreams_warns(self, runner, config, monkeypatch):
        """Control-only mode is a supported deployment, so an explicit
        `"enabled": false` is an advisory, not a gate failure."""
        self._stub_probe(monkeypatch)
        config.write_text(
            json.dumps(
                {
                    "enabled": False,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        check = self._check_by_id(result, "proxy_enabled")
        assert check is not None
        assert check["status"] == "WARN"
        assert "control-only mode" in check["detail"]

    def test_env_enabled_overrides_unset_file(self, runner, config, monkeypatch):
        """The check reads the env-overlaid config the server would run with,
        so MEMTOMEM_STM_PROXY__ENABLED=true clears the file-level omission."""
        self._stub_probe(monkeypatch)
        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "proxy_enabled")
        assert check is not None
        assert check["status"] == "PASS"

    def test_env_only_upstreams_with_disabled_proxy_fail(self, runner, config, monkeypatch):
        """MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__* supplies servers the file
        never mentions, and they are just as inert. Scoping doctor to the
        file's servers would report `no upstream servers configured` and exit
        0 for a runtime that has one it will never advertise — and the whole
        report must agree, so the env server is probed like any other."""
        probed: dict[str, dict] = {}
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            probed.update(servers)
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        config.write_text(
            json.dumps({"cache": {"tool_annotation_policy": "strict"}}), encoding="utf-8"
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FX__PREFIX", "fx")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FX__COMMAND", "fx-server")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 1, result.output
        check = self._check_by_id(result, "proxy_enabled")
        assert check is not None
        assert check["status"] == "FAIL"
        assert "1 configured upstream server(s)" in check["detail"]
        # No contradicting "no upstream servers configured" alongside it, and
        # the env server reaches the probe like a file-declared one.
        assert self._check_by_id(result, "upstreams") is None
        assert self._check_by_id(result, "upstream:fx")["status"] == "PASS"
        assert list(probed) == ["fx"]

    def test_env_overrides_file_server_in_probe(self, runner, config, monkeypatch):
        """Env wins over the file at runtime, so the probed command must be
        the env one — probing the shadowed file value would diagnose a server
        the proxy never starts."""
        probed: dict[str, dict] = {}
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            probed.update(servers)
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        self._healthy_config(config)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert probed["fake"]["command"] == "env-server"

    def test_next_action_refuses_unrenderable_config_path(self, runner, tmp_path, monkeypatch):
        """`next_action` is printed verbatim, so a line-breaking character in
        the argv-supplied path must not forge an extra `next:` line — the hint
        collapses to the shared unrenderable diagnostic instead.

        The separator is U+2028 rather than a raw newline because NTFS refuses
        filenames below U+0020, so a `\\n` case cannot exist on Windows; U+2028
        is a legal filename character on both filesystems and breaks the line
        in exactly the terminals this guard is for."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE

        self._stub_probe(monkeypatch)
        config = tmp_path / "stm proxy.json"
        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        check = self._check_by_id(result, "proxy_enabled")
        assert check["status"] == "FAIL"
        # The diagnostic replaces the hint entirely: keeping the prose around
        # it would leave a `next:` line still starting with a runnable word.
        assert check["next_action"] == _HINT_UNRENDERABLE

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        next_lines = [ln for ln in result.output.splitlines() if ln.strip().startswith("next:")]
        assert f"next: {_HINT_UNRENDERABLE}" in [ln.strip() for ln in next_lines]
        # And nothing anywhere in the report forges a line out of the path —
        # the header renders it escaped like every other argv-derived value.
        assert not [ln for ln in result.output.splitlines() if ln.startswith("proxy.json")]
        assert "stm\\u2028proxy.json" in result.output

    def test_recovery_hints_are_not_runnable_commands(self, runner, config, monkeypatch):
        """Both hints tell you to edit a file; a pasted `next:` line must be
        inert, not the shell's `set` builtin rewriting positional params."""
        self._stub_probe(monkeypatch)
        for extra in ({}, {"enabled": False}):
            config.write_text(
                json.dumps(
                    {
                        **extra,
                        "cache": {"tool_annotation_policy": "strict"},
                        "upstream_servers": {
                            "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                        },
                    }
                ),
                encoding="utf-8",
            )
            result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
            hint = self._check_by_id(result, "proxy_enabled")["next_action"]
            assert hint.startswith("#"), hint

    def test_disabled_without_upstreams_skips_check(self, runner, config, monkeypatch):
        """Nothing is inert without upstreams — the existing `upstreams` WARN
        already covers an empty config, so the check is omitted entirely."""
        self._stub_probe(monkeypatch)
        config.write_text(
            json.dumps({"cache": {"tool_annotation_policy": "strict"}, "upstream_servers": {}}),
            encoding="utf-8",
        )

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert self._check_by_id(result, "proxy_enabled") is None
        assert self._check_by_id(result, "upstreams")["status"] == "WARN"

    def test_active_ollama_embedding_inventory_passes(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {
                        "scorer": "embedding",
                        "embedding_provider": "ollama",
                        "embedding_model": "nomic-embed-text",
                    },
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            assert timeout == 10
            assert len(dependencies) == 1
            assert dependencies[0].base_url == "http://localhost:11434"
            assert dependencies[0].models == ("nomic-embed-text",)
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0], frozenset({"nomic-embed-text:latest"})
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        ollama_line = next(line for line in result.output.splitlines() if "Ollama endpoint" in line)
        assert "PASS" in ollama_line
        assert "nomic-embed-text" in ollama_line

        json_result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert json_result.exit_code == 0
        payload = json.loads(json_result.output)
        ollama_checks = [
            check for check in payload["checks"] if check["id"].startswith("ollama_endpoint:")
        ]
        assert len(ollama_checks) == 1
        assert ollama_checks[0]["status"] == "PASS"

    def test_env_overlay_can_activate_ollama_embedding(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__RELEVANCE_SCORER__SCORER", "embedding")

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        seen = False

        async def fake_probe_ollama(dependencies, timeout):
            nonlocal seen
            seen = True
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0], frozenset({"nomic-embed-text:latest"})
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert seen is True

    def test_dead_ollama_embedding_endpoint_fails(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {
                        "scorer": "embedding",
                        "embedding_base_url": "http://127.0.0.1:9",
                    },
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", "--timeout", "1", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "FAIL" in result.output
        assert "Ollama endpoint" in result.output
        # A non-default port must NOT get plain `ollama serve` — that would
        # start the default instance while doctor keeps probing this one.
        assert "ollama serve" not in result.output
        assert "verify the local Ollama at http://127.0.0.1:9" in result.output

    def test_missing_ollama_model_fails_with_safe_pull_hint(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        model = "nomic-embed-text;echo not-run"
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {
                        "scorer": "embedding",
                        "embedding_model": model,
                    },
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            return [proxy_mod._OllamaProbeResult(dependencies[0], frozenset())]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        next_line = next(line for line in result.output.splitlines() if "ollama pull" in line)
        assert shlex.split(next_line.split("next: ", 1)[1]) == [
            "ollama",
            "pull",
            model,
        ]

    def test_shared_ollama_endpoint_groups_embedding_and_llm_models(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {"scorer": "embedding"},
                    "default_compression": "llm_summary",
                    "upstream_servers": {
                        "fake": {
                            "prefix": "fk",
                            "transport": "stdio",
                            "command": "x",
                            "llm": {
                                "provider": "ollama",
                                "model": "qwen3:4b",
                                "base_url": "http://localhost:11434/",
                            },
                            "tool_overrides": {
                                "special": {
                                    "llm": {
                                        "provider": "ollama",
                                        "model": "gemma3",
                                        "base_url": "http://localhost:11434",
                                    }
                                }
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        calls = 0

        async def fake_probe_ollama(dependencies, timeout):
            nonlocal calls
            calls += 1
            assert len(dependencies) == 1
            assert dependencies[0].models == (
                "gemma3",
                "nomic-embed-text",
                "qwen3:4b",
            )
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0],
                    frozenset({"gemma3:latest", "nomic-embed-text:latest", "qwen3:4b"}),
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert calls == 1
        assert result.output.count("Ollama endpoint") == 1

    def test_llm_summary_without_llm_block_fails_without_provider_probe(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "default_compression": "llm_summary",
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def unexpected_probe(*_args, **_kwargs):
            pytest.fail("missing LLM config must fail without an endpoint request")

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", unexpected_probe)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "llm_summary has no effective llm block" in result.output

    def test_extraction_and_non_ollama_providers_are_not_probed(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        monkeypatch.setenv("OPENAI_API_KEY", "test-key")
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {
                        "scorer": "embedding",
                        "embedding_provider": "openai",
                    },
                    "extraction": {"enabled": True},
                    "upstream_servers": {
                        "fake": {
                            "prefix": "fk",
                            "transport": "stdio",
                            "command": "x",
                            "llm": {"provider": "ollama", "model": "qwen3:4b"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def unexpected_probe(*_args, **_kwargs):
            pytest.fail("doctor must not probe extraction or non-Ollama providers")

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", unexpected_probe)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Ollama endpoint" not in result.output

    @staticmethod
    def _ollama_stream_response(status_code, body=b"", headers=None):
        """Build a Response whose stream is NOT pre-consumed.

        The probe reads via ``aiter_raw()`` (wire-byte accounting); a
        ``Response(content=bytes)`` arrives with its stream already consumed,
        which only a mock — never a live transport — produces.
        """
        import httpx

        async def agen():
            yield body

        return httpx.Response(status_code, content=agen(), headers=headers)

    def test_ollama_inventory_get_parses_implicit_latest(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient
        requests = []
        client_options = {}

        def handler(request):
            requests.append(request)
            return self._ollama_stream_response(
                200,
                json.dumps({"models": [{"name": "nomic-embed-text:latest"}]}).encode(),
            )

        transport = httpx.MockTransport(handler)

        def client_factory(**kwargs):
            client_options.update(kwargs)
            return real_async_client(transport=transport, **kwargs)

        # The probe imports httpx lazily (hook startup cost), so patch the
        # real module attribute rather than a name on proxy_mod.
        monkeypatch.setattr(httpx, "AsyncClient", client_factory)

        results = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))
        assert results[0].error is None
        assert results[0].available_models == frozenset({"nomic-embed-text:latest"})
        assert [request.url.path for request in requests] == ["/api/tags"]
        assert client_options == {"timeout": 3.0, "follow_redirects": False}

    def test_ollama_inventory_malformed_payloads_fail_closed(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient
        cases = [
            ((200, b"not json"), "returned invalid JSON"),
            ((200, json.dumps(["nope"]).encode()), "returned invalid model inventory"),
            ((200, json.dumps({"models": "nope"}).encode()), "returned invalid model inventory"),
            ((200, json.dumps({"models": ["nope"]}).encode()), "returned invalid model inventory"),
            (
                (200, json.dumps({"models": [{"size": 1}]}).encode()),
                "returned invalid model inventory",
            ),
            ((500, b""), "HTTP 500"),
        ]
        for (status_code, body), expected in cases:
            transport = httpx.MockTransport(
                lambda request, status_code=status_code, body=body: self._ollama_stream_response(
                    status_code, body
                )
            )
            monkeypatch.setattr(
                httpx,
                "AsyncClient",
                lambda transport=transport, **kwargs: real_async_client(
                    transport=transport, **kwargs
                ),
            )
            result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))[0]
            assert result.error == expected
            assert result.available_models == frozenset()

    def test_ollama_model_key_normalizes_implicit_latest_only(self):
        from memtomem_stm.cli import proxy as proxy_mod

        assert proxy_mod._ollama_model_key("nomic-embed-text") == "nomic-embed-text:latest"
        assert proxy_mod._ollama_model_key("qwen3:4b") == "qwen3:4b"
        # A registry host with a port must not read as an explicit model tag.
        assert (
            proxy_mod._ollama_model_key("registry.test:5000/ns/gemma3")
            == "registry.test:5000/ns/gemma3:latest"
        )

    def test_ollama_probe_error_omits_the_request_url(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        # A password httpx must percent-encode: its exception text embeds the
        # NORMALIZED request URL, which plain configured-string replacement
        # misses — the round-trippable encoded form must be scrubbed too.
        base_url = "http://alice:super secret@ollama.test:11434"
        dependency = proxy_mod._OllamaDependency(
            base_url,
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient

        def handler(request):
            raise httpx.ConnectError(
                f"could not connect to {request.url}",
                request=request,
            )

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_async_client(transport=transport, **kwargs),
        )

        result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))[0]
        assert result.error is not None
        # By type, never the message: the normalized URL it embeds cannot
        # reach the report (#1079).
        assert result.error == "ConnectError"

    def test_ollama_client_setup_failure_renders_fail_not_crash(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )

        def broken_client(**kwargs):
            raise FileNotFoundError("/nonexistent/ca-bundle.pem")

        monkeypatch.setattr(httpx, "AsyncClient", broken_client)
        result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))[0]
        assert result.error is not None
        assert result.error.startswith("FileNotFoundError")

    def test_ollama_stalled_response_hits_whole_request_deadline(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient

        # MockTransport bypasses socket I/O, so httpx's per-phase timeouts
        # never fire — only the probe's whole-request deadline can end this.
        async def handler(request):
            await asyncio.sleep(5)
            return httpx.Response(200, json={"models": []})

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_async_client(transport=transport, **kwargs),
        )

        result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 1))[0]
        assert result.error is not None
        assert result.error.startswith("TimeoutError")

    def test_collect_ollama_dependencies_matches_runtime_precedence(self):
        from memtomem_stm.cli import proxy as proxy_mod
        from memtomem_stm.proxy.config import ProxyConfig

        def collect(config_dict):
            return proxy_mod._collect_ollama_dependencies(ProxyConfig.model_validate(config_dict))

        base_server = {"prefix": "fk", "transport": "stdio", "command": "x"}
        llm = {"provider": "ollama", "model": "qwen3:4b"}

        # Explicit `compression: auto` wins over a global llm_summary default:
        # the attached llm block is dormant (mirrors _resolve_tool_config).
        deps, missing = collect(
            {
                "enabled": True,
                "default_compression": "llm_summary",
                "upstream_servers": {"fake": {**base_server, "compression": "auto", "llm": llm}},
            }
        )
        assert (deps, missing) == ([], [])

        # An omitted server compression inherits the global default.
        deps, missing = collect(
            {
                "enabled": True,
                "default_compression": "llm_summary",
                "upstream_servers": {"fake": {**base_server, "llm": llm}},
            }
        )
        assert missing == []
        assert [dep.models for dep in deps] == [("qwen3:4b",)]

        # A tool override steering compression away drops that site; one
        # adding only a model rides the inherited llm_summary strategy.
        deps, missing = collect(
            {
                "enabled": True,
                "upstream_servers": {
                    "fake": {
                        **base_server,
                        "compression": "llm_summary",
                        "llm": llm,
                        "tool_overrides": {
                            "plain": {"compression": "truncate"},
                            "special": {"llm": {"provider": "ollama", "model": "gemma3"}},
                        },
                    }
                },
            }
        )
        assert missing == []
        assert [dep.models for dep in deps] == [("gemma3", "qwen3:4b")]
        usage_by_model = dict(deps[0].model_usages)
        assert usage_by_model["gemma3"] == ("server 'fake' tool 'special'",)

        # An empty embedding_base_url is preserved verbatim — the runtime
        # scorer uses the configured value as written (and would fall back to
        # BM25), so doctor must not substitute localhost and PASS.
        deps, missing = collect(
            {
                "enabled": True,
                "relevance_scorer": {"scorer": "embedding", "embedding_base_url": ""},
                "upstream_servers": {"fake": dict(base_server)},
            }
        )
        assert missing == []
        assert [(dep.base_url, dep.models) for dep in deps] == [("", ("nomic-embed-text",))]
        assert "base_url" in proxy_mod._ollama_next_action("", [])

    def test_missing_llm_block_fails_that_site_but_still_probes_others(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "default_compression": "llm_summary",
                    "relevance_scorer": {"scorer": "embedding"},
                    "upstream_servers": {
                        "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        probed = []

        async def fake_probe_ollama(dependencies, timeout):
            probed.extend(dep.base_url for dep in dependencies)
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0], frozenset({"nomic-embed-text:latest"})
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "llm_summary has no effective llm block" in result.output
        # The embedding dependency is independent of the misconfigured LLM
        # site and is still probed — the FAIL is per site, not global.
        assert probed == ["http://localhost:11434"]

    def test_missing_model_message_names_only_its_use_sites(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "relevance_scorer": {"scorer": "embedding"},
                    "upstream_servers": {
                        "fake": {
                            "prefix": "fk",
                            "transport": "stdio",
                            "command": "x",
                            "compression": "llm_summary",
                            "llm": {"provider": "ollama", "model": "qwen3:4b"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0], frozenset({"nomic-embed-text:latest"})
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "qwen3:4b (used by server 'fake')" in result.output
        missing_clause = result.output.split("missing model(s):", 1)[1].split(";", 1)[0]
        assert "embedding scorer" not in missing_clause

    def test_ollama_json_check_id_is_credential_independent(self, runner, config, monkeypatch):
        """The published check ID must not be an offline password verifier.

        A digest of the raw URL would leak 48 credential-derived bits into
        ``--json``; the ID has to be identical whatever the password is.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            return [
                proxy_mod._OllamaProbeResult(
                    dependencies[0], frozenset({"nomic-embed-text:latest"})
                )
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        ids = []
        for password in ("hunter2", "correct horse"):
            config.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "cache": {"tool_annotation_policy": "strict"},
                        "relevance_scorer": {
                            "scorer": "embedding",
                            "embedding_base_url": f"http://alice:{password}@ollama.test:11434",
                        },
                        "upstream_servers": {
                            "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                        },
                    }
                ),
                encoding="utf-8",
            )
            result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
            assert result.exit_code == 0, result.output
            payload = json.loads(result.output)
            ollama_ids = [
                check["id"]
                for check in payload["checks"]
                if check["id"].startswith("ollama_endpoint:")
            ]
            assert len(ollama_ids) == 1
            ids.append(ollama_ids[0])
        assert ids[0] == ids[1]
        # The credentialed ID = the credential-free base + a use-site digest;
        # nothing in it may derive from the password.
        base = proxy_mod._ollama_check_id("http://ollama.test:11434")
        assert ids[0].startswith(f"{base}-")

    def test_ollama_credential_only_twin_endpoints_get_distinct_ids(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "one": {
                            "prefix": "p1",
                            "transport": "stdio",
                            "command": "x",
                            "compression": "llm_summary",
                            "llm": {
                                "provider": "ollama",
                                "model": "qwen3:4b",
                                "base_url": "http://alice:pw1@ollama.test:11434",
                            },
                        },
                        "two": {
                            "prefix": "p2",
                            "transport": "stdio",
                            "command": "x",
                            "compression": "llm_summary",
                            "llm": {
                                "provider": "ollama",
                                "model": "qwen3:4b",
                                "base_url": "http://bob:pw2@ollama.test:11434",
                            },
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            return [
                proxy_mod._OllamaProbeResult(dependency, frozenset({"qwen3:4b"}))
                for dependency in dependencies
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        ollama_ids = [
            check["id"] for check in payload["checks"] if check["id"].startswith("ollama_endpoint:")
        ]
        assert len(ollama_ids) == 2
        assert len(set(ollama_ids)) == 2
        # Same stripped identity: both twins carry a use-site digest suffix
        # on a shared credential-free base (never ordinals, whose numbering
        # shifted when an unrelated twin appeared).
        bases = set()
        for check_id in ollama_ids:
            prefix, digest_part = check_id.split(":", 1)
            assert prefix == "ollama_endpoint"
            base, dash, site_digest = digest_part.partition("-")
            # Full-length site digest: 8-hex prefixes provably collide.
            assert dash and len(base) == 12 and len(site_digest) == 64
            bases.add(base)
            for secret in ("alice", "pw1", "bob", "pw2"):
                assert secret not in check_id
        assert len(bases) == 1

    def test_ollama_check_id_unparseable_authority_hides_credentials(self):
        from memtomem_stm.cli import proxy as proxy_mod

        schemeless = proxy_mod._ollama_check_id("alice:hunter2@ollama.test:11434")
        rotated = proxy_mod._ollama_check_id("alice:rotated@ollama.test:11434")
        single_slash = proxy_mod._ollama_check_id("http:/alice:hunter2@ollama.test:11434")
        # These parse without a netloc (credentials land in scheme/path), so
        # the digest must come from a fixed sentinel — nothing
        # password-dependent survives.
        assert schemeless == rotated == single_slash

    def test_ollama_twin_id_mapping_survives_rotation_and_insertion(
        self, runner, config, monkeypatch
    ):
        """Each use site must keep its ID across password and twin changes.

        The twin discriminator derives from the use sites, so neither a
        rotated password (which flips a raw-URL sort) nor an inserted twin
        that sorts first (which renumbered ordinals) may move an existing ID.
        """
        from memtomem_stm.cli import proxy as proxy_mod

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        async def fake_probe_ollama(dependencies, timeout):
            return [
                proxy_mod._OllamaProbeResult(dependency, frozenset()) for dependency in dependencies
            ]

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(proxy_mod, "_probe_ollama_dependencies", fake_probe_ollama)

        def site_ids(*servers):
            config.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "cache": {"tool_annotation_policy": "strict"},
                        "upstream_servers": {
                            name: {
                                "prefix": prefix,
                                "transport": "stdio",
                                "command": "x",
                                "compression": "llm_summary",
                                "llm": {
                                    "provider": "ollama",
                                    "model": "qwen3:4b",
                                    "base_url": url,
                                },
                            }
                            for name, prefix, url in servers
                        },
                    }
                ),
                encoding="utf-8",
            )
            result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
            payload = json.loads(result.output)
            mapping = {}
            for check in payload["checks"]:
                if check["id"].startswith("ollama_endpoint:"):
                    site = next(n for n, _, _ in servers if f"'{n}'" in check["detail"])
                    mapping[site] = check["id"]
            return mapping

        before = site_ids(
            ("one", "p1", "http://u:1@ollama.test:11434"),
            ("two", "p2", "http://u:2@ollama.test:11434"),
        )
        assert len(set(before.values())) == 2

        # Rotating site one's password from 1 to 9 flips a raw-URL sort
        # (u:1@ < u:2@ but u:9@ > u:2@); the mapping must not move.
        rotated = site_ids(
            ("one", "p1", "http://u:9@ollama.test:11434"),
            ("two", "p2", "http://u:2@ollama.test:11434"),
        )
        assert rotated == before

        # A third twin whose use site sorts before the others must get its
        # own ID without renumbering theirs.
        grown = site_ids(
            ("one", "p1", "http://u:1@ollama.test:11434"),
            ("two", "p2", "http://u:2@ollama.test:11434"),
            ("a-early", "p0", "http://u:3@ollama.test:11434"),
        )
        assert grown["one"] == before["one"]
        assert grown["two"] == before["two"]
        assert grown["a-early"] not in {before["one"], before["two"]}

        # 1 -> 2 -> 1: a credentialed endpoint carries its suffix from first
        # publication, so gaining and losing its only twin never flips its ID.
        solo = site_ids(("one", "p1", "http://u:1@ollama.test:11434"))
        assert solo["one"] == before["one"]

        # Mixed 1 -> 2 -> 1: an UNCREDENTIALED endpoint's bare base ID is
        # already distinct from every suffixed credentialed ID, so a
        # credentialed twin appearing or disappearing must not move it.
        plain_solo = site_ids(("one", "p1", "http://ollama.test:11434"))
        mixed = site_ids(
            ("one", "p1", "http://ollama.test:11434"),
            ("two", "p2", "http://u:2@ollama.test:11434"),
        )
        assert mixed["one"] == plain_solo["one"]
        assert mixed["two"] != mixed["one"]

        # Two uncredentialed URLs that normalize to one stripped identity
        # (urlsplit lowercases the scheme) exercise the uncredentialed
        # collision fallback: both must come back suffixed and distinct.
        uncred_twins = site_ids(
            ("one", "p1", "http://ollama.test:11434"),
            ("two", "p2", "HTTP://ollama.test:11434"),
        )
        assert len(set(uncred_twins.values())) == 2
        for check_id in uncred_twins.values():
            assert "-" in check_id.split(":", 1)[1]

        # A query or fragment is a credential part like userinfo (#1079): the
        # twin carries its suffix from first publication, the bare endpoint
        # keeps its bare ID through bare -> mixed -> bare, and no query value
        # enters any ID. (Before #1079 an empty "?" twin counted as
        # uncredentialed and pushed BOTH IDs onto the collision fallback.)
        query_mixed = site_ids(
            ("one", "p1", "http://ollama.test:11434"),
            ("two", "p2", "http://ollama.test:11434?token=cnryQuery"),
        )
        assert query_mixed["one"] == plain_solo["one"]
        assert "-" in query_mixed["two"].split(":", 1)[1]
        assert "cnryQuery" not in query_mixed["two"]
        assert site_ids(("one", "p1", "http://ollama.test:11434"))["one"] == plain_solo["one"]
        empty_query = site_ids(
            ("one", "p1", "http://ollama.test:11434"),
            ("two", "p2", "http://ollama.test:11434?"),
        )
        assert empty_query["one"] == plain_solo["one"]
        assert empty_query["two"] != empty_query["one"]

        # Real 8-hex sha256 prefix collision: the use sites "server '39153'"
        # and "server '74347'" share the prefix 1597babb. The full-length
        # site digest must keep these twins' IDs distinct.
        collided = site_ids(
            ("39153", "p1", "http://u:1@ollama.test:11434"),
            ("74347", "p2", "http://u:2@ollama.test:11434"),
        )
        assert len(set(collided.values())) == 2

    def test_remote_hint_escapes_hostile_model_names(self):
        from memtomem_stm.cli import proxy as proxy_mod

        hint = proxy_mod._ollama_next_action("http://ollama.remote:11434", ["evil\x1b[31mmodel"])
        assert "\x1b" not in hint
        assert "\\u001B" in hint
        assert hint.startswith("verify the remote Ollama host serves model(s) ")

    def test_ollama_next_action_scheme_and_host_validation(self):
        from memtomem_stm.cli import proxy as proxy_mod

        # Scheme matching is case-insensitive (httpx accepts HTTP://).
        assert proxy_mod._ollama_next_action("HTTP://LOCALHOST:11434", []) == "ollama serve"
        # Loopback but not the CLI's default target: plain ollama commands
        # would act on the default instance, so the hint names the endpoint.
        for url in (
            "http://127.0.0.1:9",
            "https://localhost:11434",
            "http://localhost:11434/v1",
            "http://u:pw@localhost:11434",
        ):
            hint = proxy_mod._ollama_next_action(url, ["qwen3:4b"])
            assert hint.startswith("verify the local Ollama at "), url
            assert "ollama pull" not in hint
            assert "pw" not in hint
            assert "qwen3:4b" in hint
        # Hostless, non-HTTP, or badly-ported endpoints cannot be fixed by
        # serve/pull — the client would reject the URL before connecting.
        assert "base_url" in proxy_mod._ollama_next_action("http://", [])
        assert "base_url" in proxy_mod._ollama_next_action("ftp://ollama.test:11434", [])
        assert "base_url" in proxy_mod._ollama_next_action("http://localhost:notaport", [])
        # An empty '?' / '#' delimiter is erased by urlsplit but survives in
        # the raw value the probe appends /api/tags to, so the endpoint can
        # never be reached as configured — no runnable command applies.
        for url in (
            "http://localhost:11434?",
            "http://localhost:11434#",
            "http://localhost:11434/?",
        ):
            hint = proxy_mod._ollama_next_action(url, [])
            assert "base_url" in hint, url
            assert "ollama serve" not in hint, url

    def test_ollama_oversized_inventory_fails_without_buffering(self, monkeypatch):
        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient
        monkeypatch.setattr(proxy_mod, "_OLLAMA_INVENTORY_MAX_BYTES", 64)

        def handler(request):
            return self._ollama_stream_response(200, b"x" * 200)

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_async_client(transport=transport, **kwargs),
        )
        result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))[0]
        assert result.error == "inventory response exceeds 64 bytes"

    def test_ollama_probe_counts_wire_bytes_not_decoded(self, monkeypatch):
        """A compression bomb must not materialize its decoded size.

        The probe requests identity encoding and accounts raw wire bytes. If
        it decompressed (aiter_bytes) instead, this gzip body would decode to
        VALID inventory JSON and the probe would PASS — so the invalid-JSON
        failure proves the decoded form never materialized.
        """
        import gzip

        import httpx

        from memtomem_stm.cli import proxy as proxy_mod

        dependency = proxy_mod._OllamaDependency(
            "http://ollama.test:11434",
            (("nomic-embed-text", ("embedding scorer",)),),
        )
        real_async_client = httpx.AsyncClient
        seen_accept_encoding = []

        def handler(request):
            seen_accept_encoding.append(request.headers.get("accept-encoding"))
            body = json.dumps({"models": [{"name": "nomic-embed-text:latest"}]}).encode()
            return self._ollama_stream_response(
                200,
                gzip.compress(body),
                headers={"Content-Encoding": "gzip"},
            )

        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: real_async_client(transport=transport, **kwargs),
        )
        result = asyncio.run(proxy_mod._probe_ollama_dependencies([dependency], 3))[0]
        assert seen_accept_encoding == ["identity"]
        assert result.error == "returned invalid JSON"

    def test_ltm_unconfigured_is_warn_never_fail(self, runner, config, monkeypatch):
        """LTM 미설정 scenario: WARN with the ratified messaging — names
        surfacing as the only casualty, never reads as an install failure."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0
        ltm_line = next(line for line in result.output.splitlines() if "ltm server" in line)
        assert "WARN" in ltm_line
        assert "FAIL" not in ltm_line
        assert "surfacing" in result.output
        assert "proxy core is unaffected" in result.output

    def test_daemon_telemetry_warns_for_both_undersized_timeouts(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 3.0, "hook_daemon_seconds": 2.5},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 5,
                            "recommendation": {
                                "status": "provisional",
                                "seconds": 9.5,
                            },
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "warm-daemon telemetry recommends 9.5s" in result.output
        assert "MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS=9.5" in result.output
        assert "outer hook deadline truncates" in result.output
        assert "MEMTOMEM_STM_HOOK__DAEMON_TIMEOUT_SECONDS=10" in result.output

    def test_doctor_warns_when_every_surfacing_attempt_failed(
        self, runner, config, monkeypatch
    ):
        # A failing dependency used to arrive as successful durations; it now
        # lands in the failure counters instead (#994). Reading only
        # ``samples`` therefore turned a daemon whose every search fails into
        # "PASS -- collecting telemetry", which says the opposite of what is
        # wrong. Cold samples stay out of the count: not-yet-warm IS still
        # collecting.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 3.0, "hook_daemon_seconds": 2.5},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 0,
                            "timeout_samples": 2,
                            "error_samples": 6,
                            "cold_samples": 3,
                            "pre_rpc_faults": 4,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        # WARN-only keeps doctor at exit 0 by its own contract.
        assert result.exit_code == 0, result.output
        outcomes_line = next(
            line for line in result.output.splitlines() if "surfacing outcomes" in line
        )
        assert "WARN" in outcomes_line
        # 2 timeouts + 6 errors + 4 pre-RPC faults; the 3 cold samples are not
        # failures and must not be counted.
        assert "12 surfacing request(s) since start" in result.output
        assert "2 timed out, 6 faulted after issuing one, 4 never issued one" in result.output

    def test_doctor_still_reports_collecting_for_an_unused_daemon(
        self, runner, config, monkeypatch
    ):
        # The control: zero observations of any kind is genuinely "collecting",
        # and widening the check must not turn every quiet daemon into a WARN.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 3.0, "hook_daemon_seconds": 2.5},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 0,
                            "timeout_samples": 0,
                            "error_samples": 0,
                            "cold_samples": 3,
                            "pre_rpc_faults": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "collecting telemetry (0/5 successful warm samples)" in result.output
        # No failures and no successes: the outcome check has nothing to say
        # and stays off the report entirely rather than reporting a vacuous
        # PASS an operator would read as "searches are working".
        assert "surfacing outcomes" not in result.output

    def test_doctor_reports_failures_even_once_a_recommendation_exists(
        self, runner, config, monkeypatch
    ):
        # The hole in the first version of this check: it lived inside the
        # timeout verdict's "not enough data yet" branch, so a daemon with
        # enough old successes to have a recommendation never had its failures
        # looked at, and one old success plus a thousand failures reported
        # "collecting telemetry". Failure health is independent of whether
        # there is enough data to size a timeout.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 30.0, "hook_daemon_seconds": 40.0},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 5,
                            "timeout_samples": 0,
                            "error_samples": 40,
                            "cold_samples": 0,
                            "pre_rpc_faults": 0,
                            # A ready recommendation: the timeout check is
                            # satisfied and says nothing about the 40 errors.
                            "recommendation": {"status": "ready", "seconds": 2.0},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        outcomes_line = next(
            line for line in result.output.splitlines() if "surfacing outcomes" in line
        )
        assert "WARN" in outcomes_line
        assert "40 surfacing request(s) since start" in result.output
        # The timeout check is independently satisfied and must stay PASS --
        # the point is that the two verdicts no longer gate each other.
        timeout_line = next(
            line for line in result.output.splitlines() if "surfacing timeout" in line
        )
        assert "PASS" in timeout_line

    def test_doctor_passes_outcomes_when_every_search_succeeded(
        self, runner, config, monkeypatch
    ):
        # The positive control for the WARN above: a daemon doing its job says
        # so, which is also what makes the WARN readable as a change.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 30.0, "hook_daemon_seconds": 40.0},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 12,
                            "timeout_samples": 0,
                            "error_samples": 0,
                            "cold_samples": 0,
                            "pre_rpc_faults": 0,
                            "recommendation": {"status": "ready", "seconds": 2.0},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        outcomes_line = next(
            line for line in result.output.splitlines() if "surfacing outcomes" in line
        )
        assert "PASS" in outcomes_line
        assert "no failed surfacing requests since start" in result.output

    def test_doctor_outcomes_never_puts_a_window_over_lifetime_counters(
        self, runner, config, monkeypatch
    ):
        # ``samples`` is the length of a 256-wide duration window; the failure
        # counters are cumulative since start. Reporting "N of M" over those
        # two said "1 of 257" for a daemon that had served ten thousand
        # successful searches and failed once. The check reports counts on one
        # scope instead, so there is no denominator to get wrong.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 30.0, "hook_daemon_seconds": 40.0},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            # A saturated window, which is all a long-running
                            # healthy daemon ever reports.
                            "samples": 256,
                            "timeout_samples": 0,
                            "error_samples": 1,
                            "cold_samples": 0,
                            "pre_rpc_faults": 0,
                            "recommendation": {"status": "ready", "seconds": 2.0},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "1 surfacing request(s) since start" in result.output
        # The window length must not appear as a denominator anywhere.
        assert "of 257" not in result.output
        assert "1 of 256" not in result.output

    def test_doctor_outcomes_ignores_the_raw_retrieval_series(
        self, runner, config, monkeypatch
    ):
        # ``retrieval`` is raw search/compose ops plus the synthetic searches
        # ``--measure-ltm`` issues. Folding it in let a measurement run report
        # on surfacing that never happened, and sent a retrieval-only failure
        # to `mms daemon status`, which renders only the surface series and so
        # could not explain it. ``ltm measurement`` is where measurement
        # reports.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 30.0, "hook_daemon_seconds": 40.0},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 0,
                            "timeout_samples": 0,
                            "error_samples": 0,
                            "cold_samples": 0,
                            "pre_rpc_faults": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                        "retrieval": {
                            "samples": 2,
                            "timeout_samples": 3,
                            "error_samples": 5,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        # No surfacing traffic at all: the check says nothing, rather than
        # attributing eight raw-op failures to surfacing.
        assert "surfacing outcomes" not in result.output

    def test_doctor_does_not_certify_a_daemon_that_predates_the_counters(
        self, runner, config, monkeypatch
    ):
        # A daemon still running an older build sends no ``pre_rpc_faults``.
        # Read as zero it produced "no failed surfacing requests since start" --
        # a clean bill of health for the one daemon that cannot report its
        # failures, and whose successes still include the failed round trips
        # #994 stopped counting as successes.
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 30.0, "hook_daemon_seconds": 40.0},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        # Exactly the pre-#994 shape: no ``pre_rpc_faults``.
                        "surface": {
                            "samples": 30,
                            "timeout_samples": 0,
                            "error_samples": 0,
                            "cold_samples": 0,
                            "recommendation": {"status": "ready", "seconds": 2.0},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": None,
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        outcomes_line = next(
            line for line in result.output.splitlines() if "surfacing outcomes" in line
        )
        assert "WARN" in outcomes_line
        assert "predates the surfacing outcome counters" in result.output
        assert "mms daemon restart" in result.output
        # The health claim it cannot support must not appear.
        assert "no failed surfacing requests since start" not in result.output

    def test_score_scale_mismatch_diagnostic_fails_before_ceiling_heuristic(
        self, runner, config, monkeypatch
    ):
        """#1781: the definitive core-named mismatch outranks the streak
        heuristic in the doctor's ltm score scale check and names the fix."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "ltm_server": {"connected": True, "display": "mms daemon"},
                "feedback_summary": {
                    "active_diagnostics": {
                        "score_scale_mismatch": 1,
                        "score_ceiling_below_min": 1,
                    },
                },
            },
        )

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        scale_line = next(line for line in result.output.splitlines() if "ltm score scale" in line)
        assert "FAIL" in scale_line
        assert "core reports a non-RRF score scale" in result.output
        assert "score_scale_mismatch" in result.output
        # The definitive branch preempts the heuristic wording.
        assert "unrecovered score_ceiling_below_min episode" not in result.output
        # Remedy leads with the scale gate (an active episode means the
        # filter genuinely applied: gate disabled or a per-tool pin), then
        # the pin, then the rerank-specific check — never an impossible
        # core upgrade.
        assert "scale_gated_min_score" in result.output
        assert "context_tools.<tool>.min_score pin" in result.output
        assert "check surfacing.rerank" in result.output
        assert "upgrade memtomem past v0.3.11" not in result.output

    def _doctor_with_summary(self, runner, config, monkeypatch, summary, *, json_out=False):
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        monkeypatch.setattr(
            proxy_mod,
            "_surfacing_bootstrap_status",
            lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "ltm_server": {"connected": True, "display": "mms daemon"},
                "feedback_summary": summary,
            },
        )
        args = ["doctor", *_cfg_args(config)] + (["--json"] if json_out else [])
        return runner.invoke(cli, args)

    def test_opportunities_and_withheld_are_reported(self, runner, config, monkeypatch):
        summary = {"opportunities_total": 12, "events_total": 5, "withheld_total": 2}
        result = self._doctor_with_summary(runner, config, monkeypatch, summary)
        line = next(
            line for line in result.output.splitlines() if "surfacing opportunities" in line
        )
        assert "PASS" in line
        assert "12 opportunities logged, 5 surfaced, 2 withheld (holdout)" in result.output
        payload = json.loads(
            self._doctor_with_summary(runner, config, monkeypatch, summary, json_out=True).output
        )
        (check,) = [c for c in payload["checks"] if c["id"] == "surfacing_opportunities"]
        assert check["status"] == "PASS"
        assert check["detail"] == "12 opportunities logged, 5 surfaced, 2 withheld (holdout)"

    def test_no_opportunity_check_without_rows(self, runner, config, monkeypatch):
        result = self._doctor_with_summary(runner, config, monkeypatch, {"events_total": 3})
        assert "surfacing opportunities" not in result.output

    def test_measure_ltm_is_explicitly_forwarded_but_default_is_passive(
        self, runner, config, monkeypatch
    ):
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
        calls: list[bool] = []

        def fake_bootstrap(
            _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None
        ):
            assert prefer_hook_daemon is True
            calls.append(measure_ltm)
            return {
                "enabled": True,
                "feedback_enabled": False,
                "feedback_db": None,
                "timeouts": {"surfacing_seconds": 12.0, "hook_daemon_seconds": 12.5},
                "ltm_server": {
                    "route": "daemon",
                    "connected": True,
                    "display": "mms daemon",
                    "latency": {
                        "surface": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                        "retrieval": {
                            "samples": 0,
                            "recommendation": {"status": "collecting", "seconds": None},
                        },
                    },
                    "measurement": (
                        {
                            "attempted_samples": 5,
                            "completed_samples": 5,
                        }
                        if measure_ltm
                        else None
                    ),
                },
            }

        monkeypatch.setattr(proxy_mod, "_surfacing_bootstrap_status", fake_bootstrap)

        passive = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        measured = runner.invoke(cli, ["doctor", "--measure-ltm", *_cfg_args(config)])
        assert passive.exit_code == measured.exit_code == 0
        assert calls == [False, True]
        assert "ltm measurement" not in passive.output
        assert "5/5 warm sample(s) completed" in measured.output

    def test_runtime_profile_marks_missing_fastembed_and_bm25_only_as_fail(self):
        from memtomem_stm.cli.proxy import _runtime_profile_doctor_checks

        checks = _runtime_profile_doctor_checks(
            {
                "schema_version": 1,
                "config_state": "ok",
                "dependencies": {
                    "fastembed": {
                        "available": False,
                        "required_for": ["embedding"],
                    }
                },
                "missing_extras": ["onnx"],
                "search": {
                    "configured_mode": "hybrid",
                    "effective_mode": "bm25_only",
                },
            }
        )
        by_id = {item[0]: item[2] for item in checks}
        assert by_id["ltm_dependencies"] == "FAIL"
        assert by_id["ltm_retrieval_mode"] == "FAIL"

    def test_runtime_profile_intentional_bm25_only_is_warn(self):
        from memtomem_stm.cli.proxy import _runtime_profile_doctor_checks

        checks = _runtime_profile_doctor_checks(
            {
                "schema_version": 1,
                "config_state": "ok",
                "dependencies": {},
                "missing_extras": [],
                "search": {
                    "configured_mode": "bm25_only",
                    "effective_mode": "bm25_only",
                },
            }
        )
        by_id = {item[0]: item[2] for item in checks}
        assert by_id["ltm_dependencies"] == "PASS"
        assert by_id["ltm_retrieval_mode"] == "WARN"

    def test_runtime_profile_old_core_is_warn_only(self):
        from memtomem_stm.cli.proxy import _runtime_profile_doctor_checks

        checks = _runtime_profile_doctor_checks(None)
        assert [(item[0], item[2]) for item in checks] == [("ltm_runtime_profile", "WARN")]

    @pytest.mark.asyncio
    async def test_measure_ltm_primes_cold_daemon_then_collects_five_synthetic_samples(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from memtomem_stm.cli import proxy as proxy_mod
        from memtomem_stm.daemon import client as daemon_client

        config = SimpleNamespace(
            surfacing=SimpleNamespace(
                timeout_seconds=3.0,
                max_results=3,
                default_namespace=None,
                context_window_size=0,
            )
        )
        payloads = []

        async def fake_request(config, op, payload, *, timeout):
            payloads.append(payload)
            return "ok", {"ok": True, "outcome": "empty_results"}

        async def fake_ping(config, *, timeout=2.0):
            return {"ltm": "warm", "latency": {"retrieval": {"samples": 5}}}

        monkeypatch.setattr(daemon_client, "ltm_request", fake_request)
        monkeypatch.setattr(daemon_client, "ping", fake_ping)

        measurement, refreshed = await proxy_mod._measure_warm_daemon_ltm(
            config, initial_state="cold", timeout=4.0
        )
        assert measurement["primed"] is True
        assert measurement["completed_samples"] == 5
        assert measurement["attempted_samples"] == 5
        assert len(payloads) == 6  # one uncounted prime + five measured samples
        assert len({payload["query"] for payload in payloads}) == 6
        assert all(payload["top_k"] == 3 for payload in payloads)
        assert refreshed is not None and refreshed["ltm"] == "warm"

    def test_missing_config_fails_and_short_circuits(self, runner, tmp_path):
        missing = tmp_path / "nope.json"
        result = runner.invoke(cli, ["doctor", "--config", str(missing)])
        assert result.exit_code == 1
        assert "not found" in result.output
        assert "next: mms init" in result.output
        # Short-circuit: nothing downstream of the missing file is checked.
        assert "config JSON" not in result.output
        assert "ltm server" not in result.output

    def test_broken_json_fails_and_short_circuits(self, runner, config):
        """잘못된 JSON scenario."""
        config.write_text("{oops", encoding="utf-8")
        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "invalid JSON" in result.output
        assert "next: mms config validate" in result.output
        assert "config schema" not in result.output
        assert "upstream" not in result.output
        assert "ltm server" not in result.output

    def test_next_hint_is_shell_safe_for_whitespace_paths(self, runner, tmp_path):
        """Doctor's `next: mms … --config <path>` hints all interpolate the
        resolved config path via a shared `cfg_arg`. With a whitespace path
        the pasted command must round-trip through `shlex.split` to the exact
        argv. Broken JSON short-circuits to the `mms config validate` hint,
        which is enough to exercise the shared `cfg_arg` (#743)."""
        cfg_dir = tmp_path / "dir with space"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        config.write_text("{oops", encoding="utf-8")

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1

        marker = "next: "
        line = next(ln for ln in result.output.splitlines() if "mms config validate" in ln)
        argv = shlex.split(line.split(marker, 1)[1])
        assert argv == ["mms", "config", "validate", "--config", str(config.resolve())]

    def test_bad_transport_config_fails(self, runner, config, monkeypatch):
        """잘못된 transport scenario: sse without url."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {"api": {"prefix": "api", "transport": "sse"}},
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                n: StagedProbeResult(stage=ProbeStage.CONFIGURED, transport="sse", error="no url")
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "api: url is required for sse transport" in result.output

    def test_prefix_conflict_fails_with_shared_wording(self, runner, config, monkeypatch):
        """prefix 충돌 scenario: the FAIL detail is the same
        ``format_collision_error`` text the runtime load rejection uses."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "a": {"prefix": "dup", "transport": "stdio", "command": "x"},
                        "b": {"prefix": "dup", "transport": "stdio", "command": "y"},
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "Duplicate upstream prefixes detected" in result.output
        assert "unique --prefix" in result.output

    def test_offline_server_fails_with_stage_and_stdio_note(self, runner, config):
        """서버 offline scenario: a dead stdio binary FAILs after
        'configured' with the stdio-child rendering detail and a runnable
        ``command -v`` next action. Real probe — no monkeypatch."""
        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bad",
                            "transport": "stdio",
                            "command": "__nonexistent_cmd_12345__",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["doctor", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "failed after 'configured'" in result.output
        assert "stdio child process did not start" in result.output
        lookup = "where.exe" if os.name == "nt" else "command -v"
        assert f"next: {lookup} __nonexistent_cmd_12345__" in result.output

    def test_offline_server_hint_shell_quotes_command(self, runner, config):
        """The dead-stdio `command -v <command>` next-action interpolates the
        server's `command` (a free-form config value). A command with
        whitespace must stay one argv token so the pasted lookup targets the
        real binary, not a truncated name (#743, sweep site #742/#743 missed).
        Real probe — no monkeypatch, mirrors
        test_offline_server_fails_with_stage_and_stdio_note."""
        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bad",
                            "transport": "stdio",
                            "command": "/no such/dir/my binary",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["doctor", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "stdio child process did not start" in result.output
        lookup = "where.exe" if os.name == "nt" else "command -v"
        marker = "next: "
        line = next(ln for ln in result.output.splitlines() if lookup in ln)
        argv = shlex.split(line.split(marker, 1)[1])
        expected = (["where.exe"] if os.name == "nt" else ["command", "-v"]) + [
            "/no such/dir/my binary"
        ]
        assert argv == expected

    def test_offline_server_hint_suppresses_control_char_command(self, runner, config):
        """A `command` carrying a newline can't be rendered into a runnable
        lookup: pasted at cmd.exe the ``where.exe missing\\nwhoami`` hint would
        submit ``where.exe missing`` then run ``whoami`` (#751). The dead-stdio
        next-action must therefore collapse to the non-executable diagnostic —
        no ``where.exe``/``command -v``/``whoami`` in the ``next:`` line on
        either CI leg. Real probe, mirrors
        test_offline_server_hint_shell_quotes_command."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE

        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "bad": {
                            "prefix": "bad",
                            "transport": "stdio",
                            "command": "missing\nwhoami",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        result = runner.invoke(cli, ["doctor", "--timeout", "3", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "stdio child process did not start" in result.output
        # Assert on the ``next:`` line only — the FAIL ``detail`` may echo the
        # probe's OS error, which can name the command (display-escaped since
        # #755); that is error reporting, not a copy/paste hint.
        next_lines = [ln for ln in result.output.splitlines() if "next:" in ln]
        assert next_lines
        assert any(_HINT_UNRENDERABLE in ln for ln in next_lines)
        assert not any("where.exe" in ln or "command -v" in ln for ln in next_lines)
        assert not any("whoami" in ln for ln in next_lines)

    def test_cache_policy_unset_warns(self, runner, config, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config, strict_cache=False)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok() for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 0  # WARN-only
        assert "tool_annotation_policy not set" in result.output
        assert '"tool_annotation_policy": "strict"' in result.output

    def test_json_output_pure_and_staged(self, runner, config, monkeypatch):
        """``--json`` emits exactly one parseable document (no logger
        bleed) carrying the checks list and the staged server payload."""
        from memtomem_stm.cli import proxy as proxy_mod

        self._healthy_config(config)

        async def fake_probe_servers(servers, timeout):
            return {n: _probe_ok(tools=2) for n in servers}

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "warn"  # the expected LTM WARN
        check_ids = [c["id"] for c in data["checks"]]
        assert check_ids == [
            "config_file",
            "config_json",
            "config_schema",
            "proxy_enabled",
            "server_transports",
            "prefixes",
            "upstream:fake",
            "description_budget:fake",
            "host_registration",
            "cache_policy",
            "tuning",
            "ltm",
            "env_overrides",
        ]
        assert data["servers"]["fake"]["stage"] == "tools_discovered"
        assert data["surfacing"]["ltm_server"]["connected"] is False

    def test_check_label_and_detail_escaped_in_text_but_raw_in_json(
        self, runner, config, monkeypatch
    ):
        """A doctor check dict is rendered twice from one source: as a
        terminal row and as a ``--json`` entry. Only the row is escaped
        (#755) — escaping inside ``check()`` would change the document a
        consumer decodes, and the label carries the server name while the
        detail carries the probe error."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "ev\ril": {"prefix": "ev", "transport": "stdio", "command": "x"}
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                n: StagedProbeResult(stage=ProbeStage.CONFIGURED, error="boom\rFAKE PASS")
                for n in servers
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        result = runner.invoke(cli, ["doctor", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "upstream: ev\\u000Dil" in result.output
        assert "boom\\u000DFAKE PASS" in result.output
        assert "\r" not in result.output

        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        data = json.loads(result.output)
        upstream = next(c for c in data["checks"] if c["id"].startswith("upstream:"))
        assert upstream["label"] == "upstream: ev\ril"
        assert "boom\rFAKE PASS" in upstream["detail"]

    def test_json_short_circuit_omits_unexecuted_checks(self, runner, config):
        config.write_text("{oops", encoding="utf-8")
        result = runner.invoke(cli, ["doctor", "--json", *_cfg_args(config)])
        assert result.exit_code == 1
        data = json.loads(result.output)
        assert data["status"] == "fail"
        # env_overrides runs outside the config-file short-circuit — it does
        # not read the file (#847).
        assert [c["id"] for c in data["checks"]] == [
            "config_file",
            "config_json",
            "env_overrides",
        ]
        assert "servers" not in data
        assert "surfacing" not in data

    def test_output_never_contains_configured_secret_values(self, runner, config, monkeypatch):
        """Token-never-output regression through doctor: the config carries a
        header token; neither text nor ``--json`` output may echo it (probe
        errors arrive pre-sanitized from ``_probe_one`` — see
        ``TestHealth.test_probe_error_sanitizes_header_and_env_values``)."""
        from memtomem_stm.cli import proxy as proxy_mod

        config.write_text(
            json.dumps(
                {
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "api": {
                            "prefix": "api",
                            "transport": "sse",
                            "url": "https://up.example/sse",
                            "headers": {"Authorization": "Bearer sekrit-token-123"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        async def fake_probe_servers(servers, timeout):
            return {
                "api": StagedProbeResult(
                    stage=ProbeStage.TRANSPORT_CONNECTED,
                    transport="sse",
                    error="401 Unauthorized: Bearer <REDACTED>",
                )
            }

        monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)

        for extra in ([], ["--json"]):
            result = runner.invoke(cli, ["doctor", *extra, *_cfg_args(config)])
            assert result.exit_code == 1
            assert "sekrit-token-123" not in result.output
            assert "<REDACTED>" in result.output

    def test_schema_error_does_not_leak_header_value(self, runner, config):
        """A schema-validation FAIL can echo the rejected input_value (or a
        validator message quoting it). A malformed server whose sibling
        carries a secret header must not leak that header into the schema
        check's text or --json output."""
        config.write_text(
            json.dumps(
                {
                    # ``default_max_result_chars`` invalid → schema error;
                    # the sibling server carries a secret header value.
                    "default_max_result_chars": -1,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "api": {
                            "prefix": "api",
                            "transport": "sse",
                            "url": "https://up.example/sse",
                            "headers": {"Authorization": "Bearer sekrit-token-123"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        for extra in ([], ["--json"]):
            result = runner.invoke(cli, ["doctor", "--timeout", "3", *extra, *_cfg_args(config)])
            assert "sekrit-token-123" not in result.output

    def test_doctor_live_fake_server_passes(self, config):
        """Real MCP child end-to-end (bypasses ``CliRunner`` — its stderr
        buffer has no ``fileno()``; see ``TestAddValidate``). The autouse
        fixture's ``__missing_ltm__`` env is inherited by the child, so the
        LTM check stays a deterministic WARN and the run exits 0."""
        import subprocess

        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "cache": {"tool_annotation_policy": "strict"},
                    "upstream_servers": {
                        "fake": {
                            "prefix": "fk",
                            "transport": "stdio",
                            "command": sys.executable,
                            "args": [str(_FAKE_SERVER)],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from memtomem_stm.cli.proxy import cli; cli()",
                "doctor",
                "--timeout",
                "15",
                "--config",
                str(config),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
        assert "upstream: fake" in proc.stdout
        assert "Summary: 0 FAIL," in proc.stdout

    def test_doctor_uses_shared_validators_and_staged_probe(self):
        """Source inspection (mechanism pin, idiom from
        ``TestSharedValidatorWiring``): doctor must consume the same shared
        functions the runtime/CLI already use — prefix validators, the
        staged probe, the surfacing bootstrap, the cache-policy predicate,
        and the transport-field rule shared with ``add``."""
        import inspect

        from memtomem_stm.cli import proxy as cli_proxy

        assert cli_proxy.doctor.callback is not None
        src = inspect.getsource(cli_proxy.doctor.callback)
        assert "prefixes.prefix_collisions(" in src
        assert "prefixes.empty_prefix_keys(" in src
        assert "prefixes.format_collision_error(" in src
        assert "_probe_servers(" in src
        assert "_surfacing_bootstrap_status(" in src
        assert "_has_annotation_policy(" in src
        assert "_transport_field_error(" in src

    def test_health_and_add_share_the_same_probe_and_transport_rule(self):
        import inspect

        from memtomem_stm.cli import proxy as cli_proxy

        assert cli_proxy.health.callback is not None
        assert "_probe_servers(" in inspect.getsource(cli_proxy.health.callback)
        assert cli_proxy.add.callback is not None
        assert "_transport_field_error(" in inspect.getsource(cli_proxy.add.callback)


# ── probe error helpers ──────────────────────────────────────────────────


class TestRootCauseMessage:
    """Unit-test ``_root_cause_message`` directly. Cheaper than driving the
    whole CLI to exercise edge cases like deeply nested groups or
    self-referential cycles."""

    def test_returns_str_for_plain_exception(self):
        from memtomem_stm.cli.proxy import _root_cause_message

        assert _root_cause_message(ValueError("boom")) == "boom"

    def test_falls_back_to_type_name_for_empty_str(self):
        from memtomem_stm.cli.proxy import _root_cause_message

        # ``str(asyncio.CancelledError())`` is empty; the helper should
        # surface the type name rather than a useless empty string.
        import asyncio

        assert _root_cause_message(asyncio.CancelledError()) == "CancelledError"

    def test_unwraps_baseexceptiongroup_to_first_leaf(self):
        from memtomem_stm.cli.proxy import _root_cause_message

        leaf = RuntimeError("real cause")
        group = BaseExceptionGroup("unhandled errors in a TaskGroup", [leaf])
        assert _root_cause_message(group) == "real cause"

    def test_unwraps_nested_groups(self):
        from memtomem_stm.cli.proxy import _root_cause_message

        leaf = ConnectionError("network down")
        inner = BaseExceptionGroup("inner", [leaf])
        outer = BaseExceptionGroup("outer", [inner])
        assert _root_cause_message(outer) == "network down"


class TestSurfacingCommand:
    """`mms surfacing <server> [on|off]` toggles per-upstream surfacing in
    stm_proxy.json; `mms list` renders the effective state (SURFACING
    column — #614 moved the per-server view off `mms status`)."""

    @staticmethod
    def _seed(config: Path, *, surfacing_enabled: bool | None = None) -> None:
        entry: dict = {"prefix": "c7", "command": "echo", "args": []}
        if surfacing_enabled is not None:
            entry["surfacing_enabled"] = surfacing_enabled
        config.write_text(
            json.dumps({"enabled": True, "upstream_servers": {"context7": entry}}),
            encoding="utf-8",
        )

    def test_show_defaults_to_on(self, runner, config):
        self._seed(config)
        result = runner.invoke(cli, ["surfacing", "context7", *_cfg_args(config)])
        assert result.exit_code == 0
        assert "surfacing for 'context7': on" in result.output

    def test_off_persists_flag(self, runner, config):
        self._seed(config)
        result = runner.invoke(cli, ["surfacing", "context7", "off", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(config.read_text())
        assert data["upstream_servers"]["context7"]["surfacing_enabled"] is False

    def test_on_re_enables(self, runner, config):
        self._seed(config, surfacing_enabled=False)
        result = runner.invoke(cli, ["surfacing", "context7", "on", *_cfg_args(config)])
        assert result.exit_code == 0
        data = json.loads(config.read_text())
        assert data["upstream_servers"]["context7"]["surfacing_enabled"] is True

    def test_unknown_server_errors(self, runner, config):
        self._seed(config)
        result = runner.invoke(cli, ["surfacing", "ghost", "off", *_cfg_args(config)])
        assert result.exit_code != 0
        assert "not found" in result.output

    def test_invalid_state_rejected(self, runner, config):
        self._seed(config)
        result = runner.invoke(cli, ["surfacing", "context7", "maybe", *_cfg_args(config)])
        assert result.exit_code != 0

    def test_list_renders_surfacing_off(self, runner, config):
        """#614: the per-server surfacing state's visible home is the
        ``mms list`` SURFACING column (status is a config summary now)."""
        self._seed(config, surfacing_enabled=False)
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        header = next(line for line in result.output.splitlines() if "SURFACING" in line)
        row = next(line for line in result.output.splitlines() if line.startswith("context7"))
        assert row[header.index("SURFACING") :].startswith("off")

    def test_list_renders_surfacing_on_by_default(self, runner, config):
        self._seed(config)
        result = runner.invoke(cli, ["list", *_cfg_args(config)])
        assert result.exit_code == 0
        header = next(line for line in result.output.splitlines() if "SURFACING" in line)
        row = next(line for line in result.output.splitlines() if line.startswith("context7"))
        assert row[header.index("SURFACING") :].startswith("on")


def _split_stream_runner() -> CliRunner:
    """A runner whose ``stdout`` holds no stderr, on Click 8.1 too."""
    if "mix_stderr" in inspect.signature(CliRunner).parameters:
        return CliRunner(mix_stderr=False)
    return CliRunner()


class TestTune:
    """`mms tune [--apply]` — preview and apply CompressionTuner overrides (#615).

    Seeds a real metrics DB so the CLI exercises the same offline
    MetricsStore → CompressionTuner path the command wires up; recommendation
    heuristics themselves are covered in tests/test_tuner.py.
    """

    @staticmethod
    def _seed_config(config: Path, metrics_db: Path, **extra) -> None:
        payload = {
            "enabled": True,
            "upstream_servers": {"srv": {"prefix": "s", "command": "npx"}},
            "metrics": {"db_path": str(metrics_db)},
            **extra,
        }
        config.write_text(json.dumps(payload), encoding="utf-8")

    @staticmethod
    def _seed_metrics(metrics_db: Path, *, server: str = "srv", tool: str = "big_tool") -> None:
        """Six calls, four ratio violations at 30000 chars → deterministic H1.

        The server omits ``max_result_chars``, so its effective budget is the
        global ``default_max_result_chars`` of 16000, not the server field's own
        default of 8000 — which is what the tuner used to report (#926). H1
        recommends max(24000, 16000 + 2000) = 24000. Call count 6 stays below
        MEDIUM_CONFIDENCE_CALLS so H3 cannot fire."""
        from memtomem_stm.proxy.metrics import CallMetrics
        from memtomem_stm.proxy.metrics_store import MetricsStore

        store = MetricsStore(metrics_db)
        store.initialize()
        try:
            for i in range(6):
                store.record(
                    CallMetrics(
                        server=server,
                        tool=tool,
                        original_chars=30000,
                        compressed_chars=8000,
                        cleaned_chars=30000,
                        compression_strategy="truncate",
                        ratio_violation=i < 4,
                    )
                )
        finally:
            store.close()

    def test_preview_no_metrics_db_is_noop_and_creates_nothing(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        result = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "nothing to tune" in result.output
        assert not metrics_db.exists()

    def test_preview_renders_diff_and_does_not_write(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        before = config.read_bytes()
        result = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "srv/big_tool" in result.output
        assert "max_result_chars: 16000 -> 24000" in result.output
        assert "violation rate" in result.output
        assert "confidence" in result.output
        assert "--apply" in result.output
        assert config.read_bytes() == before

    def test_preview_purges_feedback_per_configured_retention(self, runner, config, tmp_path):
        """The feedback store must carry compression_feedback.retention_days.

        ``tune`` opens the stores read-write and runs the server's startup
        steps (its own docstring says so, and the sibling test above pins the
        metrics half). ``initialize`` is where the feedback purge lives, so
        opening the store with 0 would make it the one place that keeps rows
        the config asked to drop (#876, codex review).
        """
        import sqlite3
        import time

        from memtomem_stm.proxy.compression_feedback_store import CompressionFeedbackStore

        metrics_db = tmp_path / "metrics.db"
        feedback_db = tmp_path / "cfb.db"
        self._seed_config(
            config,
            metrics_db,
            compression_feedback={"db_path": str(feedback_db), "retention_days": 30},
        )
        self._seed_metrics(metrics_db)
        store = CompressionFeedbackStore(feedback_db, retention_days=0)
        store.initialize()
        try:
            store.record("srv", "big_tool", "truncated", "aged out", None)
            store.record("srv", "big_tool", "truncated", "still fresh", None)
            store._db.execute(
                "UPDATE compression_feedback SET created_at = ? WHERE missing = 'aged out'",
                (time.time() - 90 * 86400.0,),
            )
            store._db.commit()
        finally:
            store.close()

        result = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert result.exit_code == 0, result.output

        db = sqlite3.connect(str(feedback_db))
        try:
            rows = [r[0] for r in db.execute("SELECT missing FROM compression_feedback")]
        finally:
            db.close()
        assert rows == ["still fresh"], (
            "tune opened the feedback store without the configured retention"
        )

    def test_preview_respects_configured_max_history(self, runner, config, tmp_path):
        """The tune store must carry metrics.max_history: initialize() runs
        the per-source retention reconciliation, so the constructor default
        (10k) would silently delete rows that a larger configured cap says
        to keep (codex review round 3)."""
        import sqlite3
        import time

        from memtomem_stm.proxy.metrics_store import MetricsStore

        metrics_db = tmp_path / "metrics.db"
        self._seed_config(
            config, metrics_db, metrics={"db_path": str(metrics_db), "max_history": 20000}
        )
        store = MetricsStore(metrics_db, max_history=20000)
        store.initialize()
        try:
            now = time.time()
            store._db.executemany(
                "INSERT INTO proxy_metrics (server, tool, original_chars, "
                "compressed_chars, cleaned_chars, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [("srv", "big_tool", 1, 1, 1, "mcp", now) for _ in range(15000)],
            )
            store._db.commit()
        finally:
            store.close()

        result = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        db = sqlite3.connect(str(metrics_db))
        try:
            count = db.execute("SELECT COUNT(*) FROM proxy_metrics").fetchone()[0]
        finally:
            db.close()
        assert count == 15000, "tune reconciled with the default cap instead of the configured one"

    def test_preview_json_shape(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        result = runner.invoke(cli, ["tune", "--json", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["since_hours"] == 24.0
        assert payload["tool_filter"] is None
        assert payload["skipped"] == []
        (change,) = payload["changes"]
        assert change["server"] == "srv"
        assert change["tool"] == "big_tool"
        assert change["field"] == "max_result_chars"
        assert change["current"] == "16000"
        assert change["recommended"] == "24000"
        assert change["confidence"] == "low"

    @pytest.mark.parametrize("tool_filter", ["", "missing_tool"])
    def test_unmatched_tool_filter_does_not_apply_other_tools(
        self, runner, config, tmp_path, tool_filter
    ):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        before = config.read_bytes()

        result = runner.invoke(
            cli, ["tune", "--apply", "--yes", "--tool", tool_filter, *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[-1] == "No recommendations."
        assert config.read_bytes() == before
        assert not list(config.parent.glob("stm_proxy.json.bak-*"))

    @staticmethod
    def _age_metrics(metrics_db: Path, hours: float) -> None:
        import sqlite3

        db = sqlite3.connect(str(metrics_db))
        try:
            db.execute("UPDATE proxy_metrics SET created_at = created_at - ?", (hours * 3600.0,))
            db.commit()
        finally:
            db.close()

    @pytest.mark.parametrize(
        ("age_hours", "flag", "shown"),
        [(48, (), "24h"), (1, ("--since-hours", "0.5"), "0.5h")],
    )
    def test_no_recommendations_names_the_window_it_read(
        self, runner, config, tmp_path, age_hours, flag, shown
    ):
        """Rows older than the window leave nothing to analyse; say which window.

        `mms status` and `mms doctor` count every retained row when they point
        here, so a bare "No recommendations." read as "nothing to tune at all".
        """
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        self._age_metrics(metrics_db, age_hours)

        result = runner.invoke(cli, ["tune", *flag, *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[-2:] == [
            f"Analysed the last {shown}; a larger --since-hours widens the window.",
            "No recommendations.",
        ]

    def test_a_wider_window_finds_the_aged_rows_and_prints_no_window_line(
        self, runner, config, tmp_path
    ):
        """Control: the same rows are recommendations once the window reaches them."""
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        self._age_metrics(metrics_db, 48)

        result = runner.invoke(cli, ["tune", "--since-hours", "72", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "Tuning recommendations (last 72h): 1 tool(s)" in result.output
        assert "Analysed the last" not in result.output
        assert "No recommendations." not in result.output

    def test_the_default_window_finds_rows_a_half_hour_window_misses(
        self, runner, config, tmp_path
    ):
        """Control for the 0.5h case above: the window shown is the window read."""
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        self._age_metrics(metrics_db, 1)

        result = runner.invoke(cli, ["tune", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "Tuning recommendations (last 24h): 1 tool(s)" in result.output
        assert "Analysed the last" not in result.output

    @pytest.mark.parametrize(
        "extra", [(), ("--json",), ("--apply", "--yes"), ("--json", "--apply")]
    )
    @pytest.mark.parametrize("value", ["-1", "0", "nan", "-inf"])
    def test_a_window_that_is_no_elapsed_time_is_refused(
        self, config, tmp_path, monkeypatch, value, extra
    ):
        """Exit 2 naming the option, before a store is opened or the config written.

        ``--json --apply`` is a usage error of its own, so the option's name is
        what shows this check ran.
        """
        from memtomem_stm.proxy.metrics_store import MetricsStore

        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        before = config.read_bytes()
        opened: list[object] = []
        monkeypatch.setattr(MetricsStore, "initialize", lambda self: opened.append(self))

        result = _split_stream_runner().invoke(
            cli, ["tune", "--since-hours", value, *extra, *_cfg_args(config)]
        )

        assert result.exit_code == 2, result.output
        assert result.stdout == ""
        assert "Invalid value for '--since-hours'" in result.stderr
        assert "greater than 0" in result.stderr
        assert opened == []
        assert config.read_bytes() == before

    @pytest.mark.parametrize("seeded", [True, False], ids=["metrics", "no-metrics-db"])
    def test_an_unbounded_window_is_null_in_json(self, config, tmp_path, seeded):
        """``Infinity`` is not JSON; null says there is no lower bound."""
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        if seeded:
            self._seed_metrics(metrics_db)
            self._age_metrics(metrics_db, 48)

        result = _split_stream_runner().invoke(
            cli, ["tune", "--json", "--since-hours", "inf", *_cfg_args(config)]
        )

        assert result.exit_code == 0, result.output

        def refuse(constant: str) -> None:
            raise AssertionError(f"not JSON: {constant}")

        payload = json.loads(result.stdout, parse_constant=refuse)
        assert payload["since_hours"] is None
        assert len(payload["changes"]) == (1 if seeded else 0)

    def test_an_unbounded_window_reads_aged_rows_and_says_so(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        self._age_metrics(metrics_db, 48)

        result = runner.invoke(cli, ["tune", "--since-hours", "inf", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        assert "Tuning recommendations (all retained rows): 1 tool(s)" in result.output

    def test_an_unbounded_window_with_nothing_to_tune_gets_no_window_line(
        self, runner, config, tmp_path
    ):
        """It cannot be widened. The seeded rows do recommend, so a filter empties it."""
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        self._age_metrics(metrics_db, 48)

        result = runner.invoke(
            cli,
            ["tune", "--since-hours", "inf", "--tool", "missing_tool", *_cfg_args(config)],
        )

        assert result.exit_code == 0, result.output
        assert result.output.splitlines()[-1] == "No recommendations."
        assert "Analysed the last" not in result.output

    def test_a_skipped_recommendation_gets_no_window_line(self, runner, config, tmp_path):
        """A recommendation that cannot be written is not a window problem."""
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db, server="ghost")

        result = runner.invoke(cli, ["tune", *_cfg_args(config)])

        assert result.exit_code == 0, result.output
        lines = result.output.splitlines()
        assert lines[0].startswith("Skipped: ghost/big_tool: ")
        assert lines[-1] == "No recommendations."
        assert "Analysed the last" not in result.output

    def test_json_with_apply_is_a_usage_error(self, runner, config, tmp_path):
        self._seed_config(config, tmp_path / "metrics.db")
        result = runner.invoke(cli, ["tune", "--json", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 2
        assert "preview format" in result.output

    def test_apply_yes_writes_typed_overrides_and_preserves_unknown_keys(
        self, runner, config, tmp_path
    ):
        from memtomem_stm.proxy.config import ProxyConfig

        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db, future_top_level={"keep": 1})
        data = json.loads(config.read_text())
        data["upstream_servers"]["srv"]["future_server_key"] = "keep me"
        config.write_text(json.dumps(data), encoding="utf-8")
        self._seed_metrics(metrics_db)

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "Applied 1 override(s) to 1 tool(s)." in result.output

        saved = json.loads(config.read_text())
        override = saved["upstream_servers"]["srv"]["tool_overrides"]["big_tool"]
        assert override["max_result_chars"] == 24000
        assert isinstance(override["max_result_chars"], int)
        assert saved["future_top_level"] == {"keep": 1}
        assert saved["upstream_servers"]["srv"]["future_server_key"] == "keep me"
        assert ProxyConfig.model_validate(saved).upstream_servers["srv"] is not None

    def test_apply_creates_timestamped_backup_with_original_bytes(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        before = config.read_bytes()

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        backups = sorted(config.parent.glob("stm_proxy.json.bak-*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == before
        if sys.platform != "win32":  # chmod is a near-no-op on Windows
            assert (backups[0].stat().st_mode & 0o777) == 0o600
        assert str(backups[0]) in result.output  # restore hint names the backup

    @staticmethod
    def _seed_missing_example(config: Path, tmp_path: Path, budget: int) -> None:
        """Ten 2000-char calls kept whole, and three missing-example reports."""
        from memtomem_stm.proxy.compression_feedback_store import CompressionFeedbackStore
        from memtomem_stm.proxy.metrics import CallMetrics
        from memtomem_stm.proxy.metrics_store import MetricsStore

        metrics_db = tmp_path / "metrics.db"
        feedback_db = tmp_path / "cfb.db"
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {
                        "srv": {
                            "prefix": "s",
                            "command": "npx",
                            "compression": "truncate",
                            "max_result_chars": budget,
                        }
                    },
                    "metrics": {"db_path": str(metrics_db)},
                    "compression_feedback": {"db_path": str(feedback_db), "retention_days": 30},
                }
            ),
            encoding="utf-8",
        )
        metrics = MetricsStore(metrics_db)
        metrics.initialize()
        try:
            for _ in range(10):
                metrics.record(
                    CallMetrics(
                        server="srv",
                        tool="t",
                        original_chars=2000,
                        compressed_chars=2000,
                        cleaned_chars=2000,
                        compression_strategy="truncate",
                        compression_accounting="initial_response_v1",
                    )
                )
        finally:
            metrics.close()
        feedback = CompressionFeedbackStore(feedback_db, retention_days=0)
        feedback.initialize()
        try:
            for i in range(3):
                feedback.record("srv", "t", "missing_example", f"report {i}", None)
        finally:
            feedback.close()

    def test_missing_example_feedback_does_not_apply_a_cut(self, runner, config, tmp_path):
        """A 50000 budget was written down to 16000 under an "increase" reason.

        The tuner emitted H2's 2200 and H4's 16000; the merge kept the larger,
        which was still a cut.
        """
        self._seed_missing_example(config, tmp_path, budget=50000)
        before = config.read_bytes()

        preview = runner.invoke(cli, ["tune", "--json", *_cfg_args(config)])
        assert preview.exit_code == 0, preview.output
        assert json.loads(preview.output)["changes"] == []

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert config.read_bytes() == before
        assert not list(config.parent.glob("stm_proxy.json.bak-*"))

    def test_missing_example_feedback_applies_a_raise(self, runner, config, tmp_path):
        """Positive control: below the recommendation the raise is written."""
        self._seed_missing_example(config, tmp_path, budget=8000)

        preview = runner.invoke(cli, ["tune", "--json", *_cfg_args(config)])
        assert preview.exit_code == 0, preview.output
        (change,) = json.loads(preview.output)["changes"]
        assert (change["current"], change["recommended"]) == ("8000", "16000")

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        saved = json.loads(config.read_text())
        assert saved["upstream_servers"]["srv"]["tool_overrides"]["t"]["max_result_chars"] == 16000

    def test_restore_hint_is_shell_safe_for_whitespace_paths(self, runner, tmp_path):
        """The `restore with: cp ...` hint must survive paste-back when the
        config path contains whitespace (easy on macOS). Round-trip the printed
        line through `shlex.split` and assert it parses to the exact argv — a
        raw `cp {backup} {resolved}` would split the path into wrong args (#741)."""
        cfg_dir = tmp_path / "dir with space"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        metrics_db = cfg_dir / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        backups = sorted(cfg_dir.glob("stm_proxy.json.bak-*"))
        assert len(backups) == 1

        marker = "restore with: "
        line = next(ln for ln in result.output.splitlines() if marker in ln)
        argv = shlex.split(line.split(marker, 1)[1])
        assert argv == ["cp", "--", str(backups[0]), str(config)]

    def test_restore_hint_is_refused_on_a_stdout_that_lacks_a_character(self, tmp_path):
        """Escaped, `cp` would name other files (#1901)."""
        from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE

        lines = {}
        for charset in ("utf-8", "cp1252"):
            cfg_dir = tmp_path / f"문서-{charset}"
            cfg_dir.mkdir()
            config = cfg_dir / "stm_proxy.json"
            self._seed_config(config, cfg_dir / "metrics.db")
            self._seed_metrics(cfg_dir / "metrics.db")
            result = CliRunner(charset=charset).invoke(
                cli, ["tune", "--apply", "--yes", *_cfg_args(config)]
            )
            assert result.exit_code == 0, result.exception
            out = result.stdout_bytes.decode(charset)
            lines[charset] = next(ln for ln in out.splitlines() if "restore with: " in ln)

        assert "restore with: cp -- " in lines["utf-8"]
        assert lines["cp1252"].endswith(f"restore with: {_HINT_UNRENDERABLE}")

    def test_restore_hint_uses_cmd_quoting_on_windows(self, runner, tmp_path, monkeypatch):
        """On win32 `_shell_join` renders the whitespace-bearing backup/config
        paths with `cmd.exe`-valid double quotes, not POSIX single quotes (#745).
        Monkeypatched platform runs the branch on POSIX runners too."""
        monkeypatch.setattr(sys, "platform", "win32")
        cfg_dir = tmp_path / "dir with space"
        cfg_dir.mkdir()
        config = cfg_dir / "stm_proxy.json"
        metrics_db = cfg_dir / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)

        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        backups = sorted(cfg_dir.glob("stm_proxy.json.bak-*"))
        assert len(backups) == 1

        marker = "restore with: "
        line = next(ln for ln in result.output.splitlines() if marker in ln)
        assert line.split(marker, 1)[1] == f'cp -- "{backups[0]}" "{config}"'

    def test_backup_same_second_collision_uses_numbered_slot(self, tmp_path, monkeypatch):
        from memtomem_stm.cli import proxy as proxy_mod

        target = tmp_path / "stm_proxy.json"
        target.write_text("{}", encoding="utf-8")
        monkeypatch.setattr(proxy_mod, "utc_now_iso", lambda: "2026-07-04T10:15:30Z")
        first = proxy_mod._backup_config_snapshot(target, "one")
        second = proxy_mod._backup_config_snapshot(target, "two")
        assert first.name == "stm_proxy.json.bak-20260704T101530Z"
        assert second.name == "stm_proxy.json.bak-20260704T101530Z.1"
        assert first.read_text() == "one"
        assert second.read_text() == "two"

    def test_apply_non_tty_without_yes_errors(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db)
        before = config.read_bytes()
        result = runner.invoke(cli, ["tune", "--apply", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "--yes" in result.output
        assert config.read_bytes() == before

    def test_apply_with_no_recommendations_writes_nothing(self, runner, config, tmp_path):
        from memtomem_stm.proxy.metrics_store import MetricsStore

        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        store = MetricsStore(metrics_db)
        store.initialize()
        store.close()
        before = config.read_bytes()
        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "No recommendations" in result.output
        assert config.read_bytes() == before
        assert list(config.parent.glob("stm_proxy.json.bak-*")) == []

    def test_apply_refuses_env_masked_invalid_raw_file(self, runner, config, tmp_path, monkeypatch):
        """A malformed per-tool entry in the FILE can be masked from the typed
        load by an env override (`_deep_merge` replaces a non-dict file leaf
        with an env-built dict). ``--apply`` edits the file, so it must refuse
        up front — otherwise a healthy sibling change strands behind the
        post-mutation validation abort. Preview still runs, with a warning."""
        metrics_db = tmp_path / "metrics.db"
        payload = {
            "enabled": True,
            "upstream_servers": {
                "srv": {
                    "prefix": "s",
                    "command": "npx",
                    "tool_overrides": {"bad": "not-a-dict"},
                }
            },
            "metrics": {"db_path": str(metrics_db)},
        }
        config.write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__SRV__TOOL_OVERRIDES__BAD__MAX_RESULT_CHARS",
            "4000",
        )
        self._seed_metrics(metrics_db)  # healthy recommendation on srv/big_tool
        before = config.read_bytes()

        applied = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert applied.exit_code == 1
        assert "as written" in applied.output
        assert config.read_bytes() == before
        assert list(config.parent.glob("stm_proxy.json.bak-*")) == []

        preview = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert preview.exit_code == 0, preview.output
        assert "as written" in preview.output  # warning still surfaces
        assert "srv/big_tool" in preview.output  # analysis itself still renders

    def test_apply_refuses_schema_invalid_config(self, runner, config, tmp_path):
        metrics_db = tmp_path / "metrics.db"
        config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "upstream_servers": {"srv": {"command": "npx", "max_result_chars": -5}},
                    "metrics": {"db_path": str(metrics_db)},
                }
            ),
            encoding="utf-8",
        )
        before = config.read_bytes()
        result = runner.invoke(cli, ["tune", "--apply", "--yes", *_cfg_args(config)])
        assert result.exit_code == 1
        assert "config validate" in result.output
        assert config.read_bytes() == before

    def test_recorded_tool_name_escaped_in_preview_and_consent_prompt(
        self, runner, config, tmp_path, monkeypatch
    ):
        """`mms tune` keys its rows on the tool name the upstream advertised,
        read back out of the metrics DB. That name reaches a `click.confirm`
        whose answer authorizes a config write, so a CR in it would overwrite
        the rendered `[Y/n]` the user is answering (#755)."""
        from memtomem_stm.cli import proxy as proxy_mod

        metrics_db = tmp_path / "metrics.db"
        self._seed_config(config, metrics_db)
        self._seed_metrics(metrics_db, tool="ev\ril")
        # Plain-confirm fallback: a TTY for the gate, no questionary.
        monkeypatch.setattr(proxy_mod, "_should_use_tui", lambda: False)
        monkeypatch.setattr(proxy_mod, "_stdin_is_tty", lambda: True)

        result = runner.invoke(cli, ["tune", *_cfg_args(config)])
        assert result.exit_code == 0, result.output
        assert "srv/ev\\u000Dil" in result.output
        assert "\r" not in result.output

        # The consent prompt on the --apply path carries the same name.
        result = runner.invoke(cli, ["tune", "--apply", *_cfg_args(config)], input="n\n")
        assert "Apply to srv/ev\\u000Dil" in result.output
        assert "\r" not in result.output


class TestMergeTuneChanges:
    """Merge policy for colliding TuningActions — unit-level, hand-built recs."""

    @staticmethod
    def _rec(server: str, tool: str, actions, confidence: str = "medium"):
        from memtomem_stm.proxy.tuner import TuningRecommendation

        return TuningRecommendation(
            server=server, tool=tool, confidence=confidence, actions=list(actions)
        )

    @staticmethod
    def _action(field: str, current: str | None, recommended: str, reason: str = "r"):
        from memtomem_stm.proxy.tuner import TuningAction

        return TuningAction(field=field, current=current, recommended=recommended, reason=reason)

    _SERVERS = {"srv": {"command": "npx"}}

    def test_compression_collision_last_wins_keeps_first_current(self):
        from memtomem_stm.cli.proxy import _merge_tune_changes

        rec = self._rec(
            "srv",
            "t",
            [
                self._action("compression", "auto", "skeleton", "pin dominant"),
                self._action("compression", None, "hybrid", "feedback: truncated"),
            ],
        )
        changes, skipped = _merge_tune_changes([rec], self._SERVERS)
        assert skipped == []
        (change,) = changes
        assert change.value == "hybrid"  # H4 (feedback) beats H3 (latency pin)
        assert change.current == "auto"  # resolved current survives the None-current winner
        assert "feedback: truncated" in change.reason
        assert "(merged 2 recommendations)" in change.reason

    @pytest.mark.parametrize("order", ["asc", "desc"])
    def test_max_result_chars_collision_takes_numeric_max(self, order):
        from memtomem_stm.cli.proxy import _merge_tune_changes

        values = ["16000", "24000"] if order == "asc" else ["24000", "16000"]
        rec = self._rec(
            "srv",
            "t",
            [self._action("max_result_chars", "8000", v) for v in values],
        )
        changes, _ = _merge_tune_changes([rec], self._SERVERS)
        (change,) = changes
        assert change.value == 24000
        assert isinstance(change.value, int)

    def test_unknown_server_is_skipped_with_warning(self):
        from memtomem_stm.cli.proxy import _merge_tune_changes

        rec = self._rec("ghost", "t", [self._action("max_result_chars", None, "16000")])
        changes, skipped = _merge_tune_changes([rec], self._SERVERS)
        assert changes == []
        assert len(skipped) == 1
        assert "ghost" in skipped[0]

    @pytest.mark.parametrize(
        "raw_entry",
        [
            "not-a-dict",
            {"command": "npx", "tool_overrides": "not-a-dict"},
            {"command": "npx", "tool_overrides": {"t": "not-a-dict"}},
        ],
        ids=["server-entry-not-dict", "tool-overrides-not-dict", "per-tool-override-not-dict"],
    )
    def test_unwritable_raw_entry_is_skipped_not_crashed(self, raw_entry):
        """An env override for ``upstream_servers`` can mask a malformed file
        entry from the typed validation the command runs, so the raw-dict
        writability guard is the only thing between the tuner and an
        AttributeError inside ``_apply_tune_changes``."""
        from memtomem_stm.cli.proxy import _merge_tune_changes

        rec = self._rec("srv", "t", [self._action("max_result_chars", None, "16000")])
        changes, skipped = _merge_tune_changes([rec], {"srv": raw_entry})
        assert changes == []
        assert len(skipped) == 1
        assert "malformed" in skipped[0]

    def test_non_numeric_budget_recommendation_is_skipped_not_fatal(self):
        from memtomem_stm.cli.proxy import _merge_tune_changes

        rec = self._rec(
            "srv",
            "t",
            [
                self._action("max_result_chars", None, "lots"),
                self._action("compression", "auto", "hybrid"),
            ],
        )
        changes, skipped = _merge_tune_changes([rec], self._SERVERS)
        (change,) = changes
        assert change.field == "compression"
        assert any("unusable" in s for s in skipped)

    def test_retention_floor_converted_to_float(self):
        from memtomem_stm.cli.proxy import _merge_tune_changes

        rec = self._rec("srv", "t", [self._action("retention_floor", None, "0.4")])
        changes, _ = _merge_tune_changes([rec], self._SERVERS)
        assert changes[0].value == 0.4
        assert isinstance(changes[0].value, float)


class TestHelpTextHasNoInternalJargon:
    """User-facing help must not cite internal planning artifacts.

    `mms project enable` on an empty registry told users to wait for
    "(W1 PR2)" / "planned post-W1", and the host/project group helps cited
    "RFC §7.x" — references to a private planning doc no user can read.
    Sweep the whole command tree so a new command can't reintroduce one.
    """

    _JARGON = ("RFC §", "W1 PR", "post-W1", "(W1)")

    def _iter_help_texts(self):
        import click

        def walk(cmd, path):
            ctx = click.Context(cmd, info_name=path)
            yield path, cmd.get_help(ctx)
            for name, sub in getattr(cmd, "commands", {}).items():
                yield from walk(sub, f"{path} {name}")

        yield from walk(cli, "mms")

    def test_no_internal_jargon_in_any_help_text(self):
        offenders = [
            (path, token)
            for path, text in self._iter_help_texts()
            for token in self._JARGON
            if token in text
        ]
        assert not offenders, f"internal jargon in user-facing help: {offenders}"

    def test_registry_empty_message_has_no_roadmap_jargon(self):
        from memtomem_stm.cli.mms_project import _REGISTRY_EMPTY_MSG

        assert "W1" not in _REGISTRY_EMPTY_MSG
        assert "mms import" in _REGISTRY_EMPTY_MSG

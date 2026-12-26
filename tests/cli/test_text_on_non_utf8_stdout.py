"""A text report reaches a stdout that cannot encode all of it (#1901).

A redirected stdout on Windows can be cp1252 or cp949. A server name can hold
any character, and STM's own sentences hold an em dash, which cp949 lacks. The
report used to end in ``UnicodeEncodeError``, part of the way through. Now what
the encoding rejects is written as ``\\uXXXX``, and a runnable command it cannot
carry is replaced, because an escaped command names something else.

Most tests also run on UTF-8. That run is the positive control: the character
is in the report, so the other run had it to write. Tests named ``preserved``
hold on the code before the fix too: they pin what it must not change.

Stderr never failed: Python opens it with ``backslashreplace``. That escaped
the commands on it too, so they are replaced in the same way (#1915).
"""

from __future__ import annotations

import ast
import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner, Result

from memtomem_stm.cli import _text_stdout
from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import _HINT_UNRENDERABLE, _shell_join, cli
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import MetricsStore

from helpers import set_home

NAME = "문서"
ESCAPED = "\\uBB38\\uC11C"
posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows advice never holds the config path (#1504)"
)


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.chdir(home)
    return home


def _config(tmp_path: Path, name: str = NAME, file: str = "proxy.json", **entry: Any) -> Path:
    path = tmp_path / file
    server = {"prefix": "docs", "transport": "stdio", "command": "mms-no-such-command", **entry}
    path.write_text(
        json.dumps({"enabled": True, "upstream_servers": {name: server}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _run(argv: list[str], charset: str = "utf-8", **kwargs: Any) -> Result:
    result = CliRunner(charset=charset).invoke(cli, argv, **kwargs)
    assert not isinstance(result.exception, UnicodeError), result.exception
    return result


def _out(result: Result, charset: str = "utf-8") -> str:
    return result.stdout_bytes.decode(charset)


def _err(result: Result, charset: str = "utf-8") -> str:
    return result.stderr_bytes.decode(charset)


# ── the report is written ─────────────────────────────────────────────────


@pytest.mark.parametrize("command", ["list", "health"])
@pytest.mark.parametrize("charset", ["cp1252", "cp932", "iso2022_jp"])
def test_a_name_the_encoding_lacks_is_escaped(tmp_path: Path, command: str, charset: str) -> None:
    argv = [command, "--config", str(_config(tmp_path))]

    utf8, other = _run(argv), _run(argv, charset)

    assert NAME in _out(utf8)
    assert ESCAPED in _out(other, charset)
    assert other.exit_code == utf8.exit_code


def test_stats(_home: Path) -> None:
    db = _home / ".memtomem" / "proxy_metrics.db"
    db.parent.mkdir(parents=True)
    store = MetricsStore(db)
    store.initialize()
    try:
        assert store.record(
            CallMetrics(
                server=NAME,
                tool="읽기",
                original_chars=100,
                compressed_chars=100,
                compression_strategy="none",
            )
        )
    finally:
        store.close()

    utf8, cp1252 = _run(["stats"]), _run(["stats"], "cp1252")

    assert "읽기" in _out(utf8)
    assert "\\uC77D\\uAE30" in _out(cp1252, "cp1252")
    assert cp1252.exit_code == 0


def test_stm_s_own_sentence_on_cp949(tmp_path: Path) -> None:
    """No name is involved: cp949 has no em dash."""
    argv = ["health", "--config", str(_config(tmp_path, "docs"))]

    utf8, cp949 = _run(argv), _run(argv, "cp949")

    assert "—" in _out(utf8)
    assert "\\u2014" in _out(cp949, "cp949")
    assert cp949.exit_code == utf8.exit_code


def test_preserved_text_the_encoding_carries(tmp_path: Path) -> None:
    argv = ["list", "--config", str(_config(tmp_path))]

    assert NAME in _out(_run(argv, "cp949"), "cp949")


@pytest.mark.parametrize("argv", [["eject", "--help"], ["doctor", "-h"], ["hook", "--help"]])
def test_help(argv: list[str]) -> None:
    utf8, cp949 = _run(argv), _run(argv, "cp949")

    assert "—" in _out(utf8)
    assert cp949.exit_code == 0
    assert "\\u2014" in _out(cp949, "cp949")


def test_the_group_s_own_help_installs_the_handler() -> None:
    """It is ASCII today, so only the installation shows."""
    seen: list[str | None] = []
    original = proxy_mod.cli.format_help

    def spy(ctx: Any, formatter: Any) -> None:
        seen.append(sys.stdout.errors)
        original(ctx, formatter)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(proxy_mod.cli, "format_help", spy)
        _run(["--help"], "cp949")

    assert seen == [_text_stdout.ERRORS]


@pytest.mark.parametrize(("charset", "bundle"), [("cp1252", NAME), ("shift_jis", "a¥b")])
def test_gateway_mode_preview_is_the_same_document(
    tmp_path: Path, charset: str, bundle: str
) -> None:
    """``¥`` raises nothing on shift_jis: it is written as a backslash."""
    config = _config(tmp_path, "docs")
    argv = ["gateway", "mode", "strict", "--bundle", bundle, "--config", str(config)]

    utf8, other = _run(argv), _run(argv, charset)

    assert utf8.exit_code == other.exit_code == 0, utf8.output
    decoder = json.JSONDecoder()
    expected, _ = decoder.raw_decode(_out(utf8))
    actual, _ = decoder.raw_decode(_out(other, charset))
    assert expected["bundle_path"] == bundle
    assert actual == expected


# ── runnable commands ─────────────────────────────────────────────────────


def _pruned_origin() -> dict[str, Any]:
    return {
        "origin": {
            "schema_version": 1,
            "source": {"kind": "claude-user", "pruned": True},
            "duplicates": [],
            "original": {"command": "npx"},
            "imported_at": "2026-06-10T00:00:00Z",
        }
    }


def test_remove_keeps_the_warning_and_replaces_the_command(tmp_path: Path) -> None:
    config = _config(tmp_path, **_pruned_origin())
    saved = config.read_bytes()
    argv = ["remove", NAME, "--yes", "--config", str(config)]
    command = _shell_join(["mms", "eject", "--config", str(config), "--", NAME])

    outputs = {}
    for charset in ("utf-8", "cp949", "cp1252"):
        config.write_bytes(saved)
        outputs[charset] = _out(_run(argv, charset), charset)

    assert command in outputs["utf-8"]
    # cp949 lacks the dash of the sentence and carries the command.
    assert "pruned \\u2014" in outputs["cp949"]
    assert command in outputs["cp949"]
    assert "leaves it registered nowhere" in outputs["cp1252"]
    assert f"run: {_HINT_UNRENDERABLE}" in outputs["cp1252"]
    assert "mms eject" not in outputs["cp1252"]


def test_a_character_changed_without_an_error_counts(tmp_path: Path) -> None:
    config = _config(tmp_path, "a¥b", **_pruned_origin())

    out = _out(_run(["remove", "a¥b", "--yes", "--config", str(config)], "shift_jis"), "shift_jis")

    assert _HINT_UNRENDERABLE in out
    assert "mms eject" not in out


@pytest.mark.parametrize("kind", ["mcp-json", "claude-project"])
def test_eject_retry_target(tmp_path: Path, _home: Path, kind: str) -> None:
    recorded = str(_home / NAME / ".mcp.json")
    log = _home / ".memtomem" / "pruned_upstreams.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "name": "plain",
        "source": {"kind": kind, "path": recorded},
        "original": {"command": "npx"},
        "pruned_at": "2026-06-10T00:00:00Z",
    }
    log.write_text(json.dumps({"schema_version": 1, "entries": [row]}), encoding="utf-8")
    argv = ["eject", "plain", "--yes", "--config", str(_config(tmp_path, "plain"))]
    retry = f"--to {shlex.quote(f'{kind}:{recorded}')}"

    out = _out(_run(argv, "cp1252"), "cp1252")

    assert retry in _out(_run(argv))
    assert f"re-run with `{_HINT_UNRENDERABLE}`" in out
    assert json.loads(_run([*argv, "--json"], "cp1252").stdout_bytes) == json.loads(
        _run([*argv, "--json"]).stdout_bytes
    )


@pytest.mark.parametrize("charset", ["utf-8", "cp1252", "shift_jis"])
@pytest.mark.parametrize("path", ["/docs/x\ty", f"/{NAME}/x\ty", "/a¥b/x\ty"])
def test_eject_retry_target_with_a_control_character(
    tmp_path: Path, _home: Path, path: str, charset: str
) -> None:
    """Escaped, the option names another path on every stdout."""
    log = _home / ".memtomem" / "pruned_upstreams.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    row = {"name": "plain", "source": {"kind": "mcp-json", "path": path}, "original": {}}
    log.write_text(json.dumps({"schema_version": 1, "entries": [row]}), encoding="utf-8")
    argv = ["eject", "plain", "--dry-run", "--config", str(_config(tmp_path, "plain"))]

    out = _out(_run(argv, charset), charset)

    assert f"re-run with `{_HINT_UNRENDERABLE}`" in out
    assert "--to 'mcp-json:" not in out
    (planned,) = json.loads(_run([*argv, "--json"], charset).stdout_bytes)["plan"]
    assert shlex.quote(f"mcp-json:{path}") in planned["error"]


@pytest.mark.parametrize("command", ["eject", "prune"])
def test_the_manual_step_of_a_failed_write(
    tmp_path: Path, _home: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    monkeypatch.setattr(proxy_mod, "_claude_mcp_remove", lambda *a, **k: (False, "no"))
    monkeypatch.setattr(proxy_mod, "_claude_mcp_add_json", lambda *a, **k: (False, "no"))
    entry = {"command": "mms-no-such-command", "args": []}
    argv = [command, NAME, "--yes", "--json"]
    if command == "prune":
        (_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {NAME: entry}}), encoding="utf-8"
        )
        expected = _shell_join(["claude", "mcp", "remove", NAME, "-s", "user"])
    else:
        argv += ["--to", "claude-user"]
        expected = _shell_join(["claude", "mcp", "add-json", NAME])
    argv += ["--config", str(_config(tmp_path))]

    utf8, cp1252 = _run(argv), _run(argv, "cp1252")

    assert f"  {expected}" in _err(utf8)
    lines = _err(cp1252, "cp1252").splitlines()
    assert lines[-1] == f"  {_HINT_UNRENDERABLE}"
    # The name in the sentence above is shown escaped, not replaced.
    assert any("\\ubb38\\uc11c" in line for line in lines)
    assert json.loads(cp1252.stdout_bytes) == json.loads(utf8.stdout_bytes)


def test_doctor_templates_keep_the_option_and_lose_the_path(tmp_path: Path) -> None:
    config = tmp_path / f"{NAME}.json"
    config.write_text("{", encoding="utf-8")
    argv = ["doctor", "--config", str(config)]

    utf8, cp1252 = _out(_run(argv)), _out(_run(argv, "cp1252"), "cp1252")

    assert f"next: mms config validate --config {_shell_join([str(config)])}" in utf8
    assert f"next: mms config validate --config {_HINT_UNRENDERABLE}" in cp1252
    # The path in a sentence is shown escaped, not replaced.
    assert f"Doctor: {tmp_path}{os.sep}{ESCAPED}.json" in cp1252


def test_preserved_doctor_json(tmp_path: Path) -> None:
    config = tmp_path / f"{NAME}.json"
    config.write_text("{", encoding="utf-8")
    argv = ["doctor", "--json", "--config", str(config)]

    utf8 = json.loads(_run(argv).stdout_bytes)

    assert NAME in json.dumps(utf8, ensure_ascii=False)
    assert json.loads(_run(argv, "cp1252").stdout_bytes) == utf8


@posix_only
@pytest.mark.parametrize("key_unusable", [False, True], ids=["unreachable", "discovery-key"])
@pytest.mark.parametrize("command", ["health", "doctor"])
def test_the_daemon_command_inside_an_ltm_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, key_unusable: bool
) -> None:
    from memtomem_stm.utils.local_key import LocalKeyError

    async def ping(*_: Any, **__: Any) -> Any:
        if key_unusable:
            raise LocalKeyError("no key")
        return None

    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "true")
    monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", "false")
    monkeypatch.setattr("memtomem_stm.daemon.client.ping", ping)
    monkeypatch.setattr(proxy_mod.shutil, "which", lambda name, **_: f"/bin/{name}")
    config = _config(tmp_path, "docs", f"{NAME}.json")
    argv = [command, "--config", str(config)]

    utf8, cp1252 = _out(_run(argv)), _out(_run(argv, "cp1252"), "cp1252")

    advised = f"env MEMTOMEM_STM_PROXY__CONFIG_PATH={shlex.quote(str(config))} mms daemon status"
    assert f"run `{advised}`" in utf8
    assert f"run `{_HINT_UNRENDERABLE}`" in cp1252
    assert "CONFIG_PATH=" not in cp1252


def test_the_follow_ups_of_an_import(tmp_path: Path, _home: Path) -> None:
    (_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {NAME: {"command": "npx"}}}), encoding="utf-8"
    )
    argv = ["add", "--from-clients", "--all"]
    outputs = {}
    for charset in ("utf-8", "cp1252"):
        config = tmp_path / f"{charset}.json"
        config.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")
        outputs[charset] = _out(_run([*argv, "--config", str(config)], charset), charset)

    undo = _shell_join(["mms", "remove", "--config", str(tmp_path / "utf-8.json"), "--", NAME])
    assert undo in outputs["utf-8"]
    assert f"Undo this import: {_HINT_UNRENDERABLE}" in outputs["cp1252"]
    # The client's own removal command, in a list under a sentence.
    assert _shell_join(["claude", "mcp", "remove", NAME, "-s", "user"]) in outputs["utf-8"]
    assert "claude mcp remove" not in outputs["cp1252"]


@pytest.mark.parametrize("charset", ["utf-8", "cp1252"])
def test_no_command_with_an_escape_is_printed_by_the_skip_hints(
    tmp_path: Path, charset: str
) -> None:
    config = tmp_path / f"{NAME}.json"
    config.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")

    out = _out(_run(["register", "--client", "skip", "--config", str(config)], charset), charset)

    commands = [ln for ln in out.splitlines() if "mcp add " in ln or "mms register" in ln]
    if charset == "utf-8":
        assert len(commands) == 3, out
        assert all(NAME in line for line in commands)
    else:
        assert commands == []
        assert out.count(_HINT_UNRENDERABLE) == 3


@pytest.mark.parametrize(
    ("argv", "command"),
    [
        (["--resume"], "mms doctor --config"),
        (["--demo", "--no-validate", "--lang", "en"], "mms health --config"),
    ],
    ids=["resume", "fresh"],
)
def test_init_follow_ups(tmp_path: Path, argv: list[str], command: str) -> None:
    outputs = {}
    for charset in ("utf-8", "cp1252"):
        config = tmp_path / f"{charset}-{NAME}.json"
        if "--resume" in argv:
            config.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")
        run = _run(["init", *argv, "--client", "skip", "--config", str(config)], charset)
        assert run.exit_code == 0, run.output
        outputs[charset] = _out(run, charset)

    assert command in outputs["utf-8"]
    assert command not in outputs["cp1252"]
    assert _HINT_UNRENDERABLE in outputs["cp1252"]


@pytest.mark.parametrize("err", [False, True], ids=["stdout", "stderr"])
@pytest.mark.parametrize("site", ["plugin", "alias"])
def test_a_note_that_can_go_to_either_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, site: str, err: bool
) -> None:
    """Each copy is checked against the stream it goes to."""

    @click.command()
    def note() -> None:
        _text_stdout.install_text_stdout()  # the group does this
        if site == "plugin":
            row = proxy_mod._PluginBypass(f"{NAME}@market", "srv", "stdio", "user")
            proxy_mod._echo_plugin_bypass([row], err=err)
        else:
            token = proxy_mod._SETUP_JSON_MODE.set(err)
            try:
                proxy_mod._keep_alias_registration(
                    "the config",
                    client="claude",
                    remove="remove it",
                    config_path=tmp_path / f"{NAME}.json",
                    replacing=False,
                )
            finally:
                proxy_mod._SETUP_JSON_MODE.reset(token)

    result = CliRunner(charset="cp1252").invoke(note)

    text = (result.stderr_bytes if err else result.stdout_bytes).decode("cp1252")
    assert _HINT_UNRENDERABLE in text
    assert "claude plugin disable" not in text and "mms register" not in text


def test_the_refresh_of_a_kept_registration(tmp_path: Path) -> None:
    entry = {
        "args": ["-m", "memtomem_stm"],
        "env": {"MEMTOMEM_STM_PROXY__CONFIG_PATH": f"/{NAME}.json"},
    }
    path = tmp_path / ".mcp.json"
    path.write_text(json.dumps({"mcpServers": {"memtomem-stm": entry}}), encoding="utf-8")

    @click.command()
    def kept() -> None:
        _text_stdout.install_text_stdout()  # the group does this
        proxy_mod._echo_kept_registration(path)

    utf8 = _out(CliRunner().invoke(kept))
    cp1252 = _out(CliRunner(charset="cp1252").invoke(kept), "cp1252")

    assert "mms register --client json" in utf8
    assert "mms register" not in cp1252
    assert _HINT_UNRENDERABLE in cp1252


def _unguarded_commands(tree: ast.Module) -> list[int]:
    """``click.echo`` / ``info`` / ``ClickException`` calls that render a command
    in place without the check for their stream. One spelling, not an inventory:
    a command built in another statement or returned by another helper is not seen."""

    def bare(node: ast.AST, guard: str) -> bool:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == guard:
                return False
            if node.func.id in {"_shell_join", "_register_command_hint"}:
                return True
        return any(bare(child, guard) for child in ast.iter_child_nodes(node))

    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = ast.unparse(node.func)
        if name not in {"click.echo", "info", "click.ClickException"}:
            continue
        to_stderr = name == "click.ClickException" or any(kw.arg == "err" for kw in node.keywords)
        guard = "for_stderr" if to_stderr else "for_stdout"
        if any(bare(arg, guard) for arg in node.args):
            found.append(node.lineno)
    return sorted(found)


def test_no_echo_renders_a_command_past_the_check() -> None:
    seen = (
        'click.echo(f"{_shell_join(a)}")\n'
        'info("x" + _shell_join(a))\n'
        "click.echo(for_stdout(_shell_join(a)), err=True)\n"
        "raise click.ClickException(_register_command_hint(a, b))\n"
    )
    fine = (
        "click.echo(for_stdout(_shell_join(a)))\n"
        "click.echo(for_stderr(_shell_join(a)), err=True)\n"
        "raise click.ClickException(for_stderr(_register_command_hint(a, b)))\n"
    )
    assert _unguarded_commands(ast.parse(seen + fine)) == [1, 2, 3, 4]

    source = Path(proxy_mod.__file__).read_text(encoding="utf-8")
    assert _unguarded_commands(ast.parse(source)) == []


@pytest.mark.parametrize("prune", [False, True], ids=["kept", "pruned"])
def test_import_follow_ups_that_name_the_config(
    tmp_path: Path, _home: Path, monkeypatch: pytest.MonkeyPatch, prune: bool
) -> None:
    monkeypatch.setattr(proxy_mod, "_claude_mcp_remove", lambda *a, **k: (True, None))
    (_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"docs": {"command": "npx"}}}), encoding="utf-8"
    )
    hints = ["mms register --client claude", "mms stats --week"]
    hints += ["mms eject --dry-run", "mms eject --config"] if prune else ["mms remove --config"]
    outputs = {}
    for charset in ("utf-8", "cp1252"):
        config = tmp_path / f"{charset}-{NAME}.json"
        config.write_text('{"enabled": true, "upstream_servers": {}}', encoding="utf-8")
        argv = ["add", "--from-clients", "--all", "--config", str(config)]
        outputs[charset] = _out(_run([*argv, *(["--prune"] if prune else [])], charset), charset)

    assert [hint for hint in hints if hint not in outputs["utf-8"]] == []
    assert [hint for hint in hints if hint in outputs["cp1252"]] == []


# ── stderr ────────────────────────────────────────────────────────────────


def test_a_config_that_does_not_parse(tmp_path: Path) -> None:
    config = tmp_path / f"{NAME}.json"
    config.write_text("{", encoding="utf-8")
    argv = ["list", "--config", str(config)]
    command = _shell_join(["mms", "config", "validate", "--config", str(config)])

    assert f"Run `{command}` for details." in _err(_run(argv))
    assert f"Run `{command}` for details." in _err(_run(argv, "cp949"), "cp949")
    assert f"Run `{_HINT_UNRENDERABLE}` for details." in _err(_run(argv, "cp1252"), "cp1252")


def test_the_json_tool_command_for_a_broken_mcp_json(
    tmp_path: Path, _home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _home / NAME
    project.mkdir()
    (project / ".mcp.json").write_text("{", encoding="utf-8")
    monkeypatch.chdir(project)
    argv = ["register", "--client", "json", "--config", str(_config(tmp_path, "docs"))]

    assert f"(python3 -m json.tool {shlex.quote(str(Path.cwd() / '.mcp.json'))})" in _err(
        _run(argv)
    )
    err = _err(_run(argv, "cp1252"), "cp1252")
    assert f"Fix the JSON ({_HINT_UNRENDERABLE}) or rename the file aside" in err


def _refuse_lookup(config: Path) -> None:
    proxy_mod._registered_name("claude", config_path=config, replacing=False)


def _refuse_alias(config: Path) -> None:
    proxy_mod._keep_alias_registration(
        "the config", client="claude", remove="remove it", config_path=config, replacing=True
    )


def _refuse_fallback(config: Path) -> None:
    Path(".mcp.json").write_text("{", encoding="utf-8")
    proxy_mod._fall_back_to_mcp_json("why", config, "mms", [], {}, replacing=False, removed=False)


def _refuse_remove(config: Path) -> None:
    proxy_mod._run_mcp_integration(
        config_path=config, client_mode="claude", replace_registration=True
    )


def _refuse_unknown_add(config: Path) -> None:
    proxy_mod._run_mcp_integration(config_path=config, client_mode="claude")


@pytest.mark.parametrize(
    ("site", "sentence"),
    [
        (_refuse_lookup, "could not tell whether STM is already registered"),
        (_refuse_alias, "a replacement does not touch"),
        (_refuse_fallback, "this run registered STM nowhere"),
        (_refuse_remove, "did not report success"),
        (_refuse_unknown_add, "it is not known whether the new one was added"),
        (
            lambda config: proxy_mod._echo_kept_with_other_config(
                [proxy_mod._KeptEntry("here", {"command": "mms", "args": []}, "json")], config
            ),
            "not known to read",
        ),
        (
            lambda config: proxy_mod._echo_originals_left("why", config, look_first=True),
            "see what can be removed with",
        ),
        (
            lambda config: proxy_mod._echo_originals_left("why", config, look_first=False),
            "remove them with",
        ),
    ],
    ids=["lookup", "alias", "fallback", "remove", "add", "other-config", "look", "prune"],
)
def test_the_commands_of_a_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: Any, sentence: str
) -> None:
    def no_answer(argv: list[str], *, timeout: int) -> Any:
        raise subprocess.TimeoutExpired(argv, timeout)

    if site is _refuse_lookup:
        monkeypatch.setattr(proxy_mod, "_run_claude_mcp", no_answer)
    else:
        known = "memtomem-stm" if site is _refuse_remove else None
        monkeypatch.setattr(proxy_mod, "_registered_name", lambda *a, **k: known)
    monkeypatch.setattr(proxy_mod, "_remove_from_claude_code", lambda: False)
    monkeypatch.setattr(
        proxy_mod, "_register_with_claude_code", lambda *a, **k: (False, "gave no answer")
    )
    config = _config(tmp_path, "docs", f"{NAME}.json")

    @click.command()
    def command() -> None:
        _text_stdout.install_text_stdout()  # the group does this
        site(config)

    utf8 = _err(CliRunner().invoke(command))
    cp1252 = _err(CliRunner(charset="cp1252").invoke(command), "cp1252")

    named = _shell_join(["--config", str(config)])
    assert sentence in utf8 and named in utf8
    assert sentence in cp1252 and _HINT_UNRENDERABLE in cp1252
    assert "--config" not in cp1252


def test_a_missing_project(tmp_path: Path) -> None:
    root = tmp_path / NAME
    root.mkdir()
    assert _run(["project", "init", str(root), "--name", "docs"]).exit_code == 0
    (root / ".mms" / "project.toml").unlink()
    argv = ["project", "show", "docs"]

    assert "`mms project init" in _err(_run(argv))
    for extra in ([], ["--json"]):
        err = _err(_run([*argv, *extra], "cp1252"), "cp1252")
        assert f"Recreate the marker with `{_HINT_UNRENDERABLE}` (enabled MCPs" in err
    assert json.loads(_run([*argv, "--json"], "cp1252").stdout_bytes) == json.loads(
        _run([*argv, "--json"]).stdout_bytes
    )


def test_the_replay_of_a_json_setup_command(tmp_path: Path, _home: Path) -> None:
    """The capture has no encoding, so the check is made when it is replayed."""
    (_home / ".mcp.json").write_text('{"mcpServers": {"mms": {"command": "x"}}}', encoding="utf-8")
    config = _config(tmp_path, "docs", f"{NAME}.json")
    argv = ["register", "--client", "json", "--json", "--config", str(config)]

    utf8, cp1252 = _run(argv), _run(argv, "cp1252")

    assert "`mms register --client skip --config" in _err(utf8)
    assert f"If that server is not STM, `{_HINT_UNRENDERABLE}` prints" in _err(cp1252, "cp1252")
    assert json.loads(cp1252.stdout_bytes) == json.loads(utf8.stdout_bytes)


def test_a_failed_json_setup_document(tmp_path: Path, _home: Path) -> None:
    """Its ``message`` is the last captured line, and that one holds the command."""
    (_home / ".mcp.json").write_text('{"mcpServers": {"mms": {"command": "x"}}}', encoding="utf-8")
    config = _config(tmp_path, "docs", f"{NAME}.json")
    argv = ["register", "--client", "json", "--config", str(config), "--replace-registration"]

    assert _HINT_UNRENDERABLE in _err(_run(argv, "cp1252"), "cp1252")
    document = json.loads(_run([*argv, "--json"], "cp1252").stdout_bytes)
    assert document == json.loads(_run([*argv, "--json"]).stdout_bytes)
    assert str(config) in document["message"]


def _init_json(charset: str, config: Path, client: str) -> tuple[str, dict[str, Any]]:
    """A fresh ``init --json`` that imports one server; the config is written anew."""
    config.unlink(missing_ok=True)
    argv = ["init", "--no-validate", "--json", "--client", client, "--config", str(config)]
    result = _run(argv, charset, input="all\n\n\n\n")
    return _err(result, charset), json.loads(result.stdout_bytes)


def test_init_json_replays_the_prune_hint(tmp_path: Path, _home: Path) -> None:
    (_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"docs": {"command": "npx"}}}), encoding="utf-8"
    )
    config = tmp_path / f"{NAME}.json"

    utf8, document = _init_json("utf-8", config, "skip")
    cp1252, other = _init_json("cp1252", config, "skip")

    assert document["ok"] and document == other
    assert _shell_join(["mms", "prune", "--all", "--config", str(config), "--dry-run"]) in utf8
    assert f"see what can be removed with: {_HINT_UNRENDERABLE}" in cp1252
    assert "mms prune --all" not in cp1252


def test_preserved_document_of_a_failed_init_json(
    tmp_path: Path, _home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its ``message`` is the line with the ``json.tool`` command."""
    (_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"docs": {"command": "npx"}}}), encoding="utf-8"
    )
    project = _home / NAME
    project.mkdir()
    (project / ".mcp.json").write_text("{", encoding="utf-8")
    monkeypatch.chdir(project)
    config = tmp_path / "proxy.json"

    _, document = _init_json("utf-8", config, "json")
    _, other = _init_json("cp1252", config, "json")

    assert not document["ok"] and document == other
    assert shlex.quote(str(Path.cwd() / ".mcp.json")) in document["message"]


def test_the_replay_masks_before_it_replaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other order cuts the command out of the secret and shows the rest."""
    secret = "token_xyz mms list"
    command = f"mms list --config {NAME}"
    config = _config(tmp_path, "docs", env={"TOKEN": secret})

    @click.command()
    @proxy_mod._setup_json_result("register")
    def setup(config_path: str) -> None:
        _text_stdout.note_command(command, "REPLACED")
        click.echo(f"skipping {secret} --config {NAME}", err=True)
        click.echo(f"run {command}", err=True)

    @click.command()
    def run() -> None:
        _text_stdout.install_text_stdout()  # the group does this
        setup.callback(config_path=str(config), as_json=True)  # type: ignore[misc]

    err = _err(CliRunner(charset="cp1252").invoke(run), "cp1252")

    assert "token_xyz" not in err
    assert "run REPLACED" in err


@pytest.mark.parametrize(
    ("charset", "name", "value"),
    [
        ("cp1252", NAME, "é😀문¥"),
        ("cp949", NAME, "é😀문¥"),
        # Nothing here is rejected: shift_jis writes the yen sign as a
        # backslash, and ``\\n`` is a valid escape for another value.
        ("shift_jis", "docs", "¥n"),
    ],
)
@pytest.mark.parametrize("kind", ["mcp-json", "cursor-user"])
def test_the_json_fragment_of_a_restore_hint(
    monkeypatch: pytest.MonkeyPatch, charset: str, name: str, value: str, kind: str
) -> None:
    """``backslashreplace`` writes ``\\xe9`` and ``\\U0001f600``, which JSON rejects."""
    payload = {"command": "npx", "args": [value, 'a"\\b\x7f']}

    def fragment(charset: str) -> Any:
        stream = io.TextIOWrapper(io.BytesIO(), encoding=charset, errors="backslashreplace")
        monkeypatch.setattr(sys, "stderr", stream)
        hint = proxy_mod._eject_manual_hint(name, kind, "/x/.mcp.json", payload)
        click.echo(_text_stdout.for_stderr(hint), err=True)
        text = stream.buffer.getvalue().decode(charset)  # type: ignore[attr-defined]
        return text, json.loads("{" + text.split("under mcpServers: ", 1)[1] + "}")

    text, restored = fragment("utf-8")
    assert name in text and value in text and restored == {name: payload}
    assert fragment(charset)[1] == {name: payload}


@pytest.mark.parametrize(
    ("directory", "name"), [(f"/{NAME}", "docs"), ("/docs", NAME)], ids=["directory", "name"]
)
def test_a_command_chain_is_replaced_as_one(
    monkeypatch: pytest.MonkeyPatch, directory: str, name: str
) -> None:
    monkeypatch.setattr(sys, "stderr", _stdout("cp1252"))

    hint = proxy_mod._eject_manual_hint(name, "claude-project", directory, {"command": "npx"})

    assert hint.startswith("cd ") and "claude mcp add-json" in hint
    assert _text_stdout.for_stderr(hint) == _HINT_UNRENDERABLE


def test_the_restore_hint_of_a_failed_eject(
    tmp_path: Path, _home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proxy_mod, "_claude_mcp_add_json", lambda *a, **k: (False, "no"))
    argv = ["eject", "docs", "--yes", "--to", f"claude-project:{_home}"]
    argv += ["--config", str(_config(tmp_path, "docs", args=["😀"]))]

    assert "&& claude mcp add-json" in _err(_run(argv))
    assert _err(_run(argv, "cp1252"), "cp1252").splitlines()[-1] == f"  {_HINT_UNRENDERABLE}"


# ── the functions ─────────────────────────────────────────────────────


def _stdout(encoding: str) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(), encoding=encoding, newline="")


def test_for_stdout_replaces_the_longest_command_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _stdout("cp1252"))
    _text_stdout.note_command(f"mms list {NAME}", "SHORT")
    _text_stdout.note_command(f"mms list {NAME} --all", "LONG")

    assert _text_stdout.for_stdout(f"run mms list {NAME} --all") == "run LONG"


@pytest.mark.parametrize("name", ["stdout", "stderr"])
@pytest.mark.parametrize("stream", [_stdout("utf-8"), _stdout("ascii"), io.StringIO(), None])
def test_these_streams_are_left_alone(
    monkeypatch: pytest.MonkeyPatch, stream: Any, name: str
) -> None:
    """Click writes UTF-8 to a stream that claims ASCII; captured text has no encoding."""
    check = getattr(_text_stdout, f"for_{name}")
    monkeypatch.setattr(sys, name, _stdout("cp1252"))
    _text_stdout.note_command(f"mms list {NAME}", "X")
    assert check(f"mms list {NAME}") == "X"
    monkeypatch.setattr(sys, name, stream)

    assert check(f"mms list {NAME}") == f"mms list {NAME}"


@pytest.mark.parametrize(("out", "err"), [("cp1252", "utf-8"), ("utf-8", "cp1252")])
def test_each_stream_is_asked_for_its_own_text(
    monkeypatch: pytest.MonkeyPatch, out: str, err: str
) -> None:
    """``mms ... > file`` on Windows: a cp1252 stdout and a UTF-8 console."""
    monkeypatch.setattr(sys, "stdout", _stdout(out))
    monkeypatch.setattr(sys, "stderr", _stdout(err))
    command = f"mms list {NAME}"
    _text_stdout.note_command(command, "X")

    assert _text_stdout.for_stdout(command) == ("X" if out == "cp1252" else command)
    assert _text_stdout.for_stderr(command) == ("X" if err == "cp1252" else command)


def test_a_path_that_is_not_text_is_refused_on_utf8_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file name with a byte that is no UTF-8: printed, it is ``\\udcff``, another name."""
    monkeypatch.setattr(sys, "stderr", _stdout("utf-8"))
    command = "python3 -m json.tool '/bad\udcff/.mcp.json'"
    _text_stdout.note_command(command, "X")

    assert _text_stdout.for_stderr(f"Fix it ({command}).") == "Fix it (X)."


def test_a_second_command_on_the_same_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Installing again would write a second BOM on a pipe, and the commands
    noted by the first one, which can hold secrets, would stay in memory."""

    class Pipe(io.BytesIO):
        def seekable(self) -> bool:
            return False

    pipe = Pipe()
    stream = io.TextIOWrapper(pipe, encoding="utf-8-sig", newline="")
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setitem(_text_stdout._commands, f"mms list {NAME}", "X")

    for _ in range(2):
        _text_stdout.install_text_stdout()
        stream.write("a")
        stream.flush()

    assert pipe.getvalue() == "aa".encode("utf-8-sig")
    assert _text_stdout._commands == {}


def test_an_astral_character_is_a_json_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _stdout("cp1252")
    monkeypatch.setattr(sys, "stdout", stream)
    _text_stdout.install_text_stdout()

    stream.write(json.dumps("\U0001f600", ensure_ascii=False))
    stream.flush()

    written = stream.buffer.getvalue().decode("ascii")  # type: ignore[attr-defined]
    assert written == '"\\uD83D\\uDE00"'
    assert json.loads(written) == "\U0001f600"


def test_a_utf8_stdout_is_not_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _stdout("utf-8"))
    _text_stdout.install_text_stdout()

    assert sys.stdout.errors == "strict"


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "iso2022_jp"])
def test_the_encoder_s_own_state_survives(monkeypatch: pytest.MonkeyPatch, encoding: str) -> None:
    text = "日本 one\ntwo 日本\n"
    stream = _stdout(encoding)
    monkeypatch.setattr(sys, "stdout", stream)
    _text_stdout.install_text_stdout()

    for line in text.splitlines(keepends=True):
        stream.write(line)
        stream.flush()

    assert stream.errors == _text_stdout.ERRORS
    assert stream.buffer.getvalue() == text.encode(encoding)  # type: ignore[attr-defined]


# ── where it is not installed ─────────────────────────────────────────────


def _errors_seen_by(monkeypatch: pytest.MonkeyPatch, target: str, argv: list[str]) -> list[Any]:
    seen: list[Any] = []
    monkeypatch.setattr(target, lambda *a, **k: seen.append(sys.stdout.errors))
    CliRunner(charset="cp1252").invoke(cli, argv, input="{}")
    return seen


def test_preserved_stdout_of_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _errors_seen_by(monkeypatch, "memtomem_stm.server.main", []) == ["strict"]


def test_preserved_stdout_of_the_runtime_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its fallback for a reply stdout cannot encode depends on the error (#757)."""
    target = "memtomem_stm.logging_setup.configure_hook_logging"
    assert _errors_seen_by(monkeypatch, target, ["hook"]) == ["strict"]


def test_the_hook_s_subcommands_are_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem_stm.cli.hook_cmd import hook_command

    seen: list[Any] = []
    install = hook_command.commands["install"]
    monkeypatch.setattr(install, "invoke", lambda ctx: seen.append(sys.stdout.errors))
    _run(["hook", "install", "--host", "claude"], "cp1252")

    assert seen == [_text_stdout.ERRORS]


@pytest.mark.parametrize("handler", ["cp1252", "cp1252:replace"])
def test_a_real_process(tmp_path: Path, _home: Path, handler: str) -> None:
    """The interpreter's own stdout. Under ``replace`` the name was ``??``."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEMTOMEM_STM_")}
    env.update({"HOME": str(_home), "USERPROFILE": str(_home), "PYTHONIOENCODING": handler})
    argv = [sys.executable, "-c", "from memtomem_stm.cli.proxy import cli; cli()"]
    argv += ["list", "--config", str(_config(tmp_path))]

    proc = subprocess.run(argv, capture_output=True, env=env, timeout=60, check=False)

    assert proc.returncode == 0, proc.stderr
    assert ESCAPED.encode() in proc.stdout


def test_the_stderr_of_a_real_process(tmp_path: Path, _home: Path) -> None:
    config = tmp_path / f"{NAME}.json"
    config.write_text("{", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEMTOMEM_STM_")}
    env.update({"HOME": str(_home), "USERPROFILE": str(_home), "PYTHONIOENCODING": "cp1252"})
    argv = [sys.executable, "-c", "from memtomem_stm.cli.proxy import cli; cli()"]
    argv += ["list", "--config", str(config)]

    proc = subprocess.run(argv, capture_output=True, env=env, timeout=60, check=False)

    assert proc.returncode == 1
    assert f"Run `{_HINT_UNRENDERABLE}` for details.".encode() in proc.stderr

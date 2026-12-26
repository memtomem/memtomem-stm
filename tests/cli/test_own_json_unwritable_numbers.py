"""STM does not lose a number beyond the range of a float in its own JSON files (#1887).

``json.loads`` reads ``1e400`` as ``inf`` and accepts the literals ``NaN`` and
``Infinity``. Written back, the proxy config got a literal that is not JSON,
``origin.original`` got ``null``, and a prune then removed the client's entry,
the only exact copy. A command that would do that refuses, names the field and
not the value, and leaves every file as it was. The client configs ``mms``
rewrites are covered by ``test_host_json_unwritable_numbers.py`` (#1876).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, NoReturn

import pytest
from click.testing import CliRunner, Result

from helpers import set_home
from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.mms_project import project_group
from memtomem_stm.cli.proxy import cli
from memtomem_stm.mms import state

REASON = "a number STM cannot write as JSON"
UNWRITABLE = pytest.mark.parametrize("number", ["1e400", "-1e400", "NaN", "Infinity"])
WRITABLE = pytest.mark.parametrize("number", ["1e308", "123456789012345678901234567890"])
AS_JSON = pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
NUMBER = "@number@"  # replaced by the literal after ``json.dumps``
SRV = {"command": "some-server", "args": ["serve"]}


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("home", "project"):
        (tmp_path / name).mkdir()
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("MMS_NO_TUI", "1")
    monkeypatch.chdir(tmp_path / "project")
    monkeypatch.setattr(proxy_mod, "_desktop_config_path", lambda: tmp_path / "desktop.json")
    return tmp_path


@pytest.fixture
def claude_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", run)
    return calls


def _write(path: Path, document: dict[str, Any], number: str = "1e400") -> bytes:
    text = json.dumps(document).replace(f'"{NUMBER}"', number)
    path.write_text(text, encoding="utf-8")
    return path.read_bytes()


def _config(sandbox: Path, document: dict[str, Any], number: str = "1e400") -> tuple[Path, bytes]:
    path = sandbox / "stm.json"
    return path, _write(path, {"enabled": True, **document}, number)


def _desktop(sandbox: Path, servers: dict[str, Any], number: str = "1e400") -> tuple[Path, bytes]:
    path = sandbox / "desktop.json"
    return path, _write(path, {"mcpServers": servers}, number)


def _upstream(**fields: Any) -> dict[str, Any]:
    return {"prefix": "srv", "transport": "stdio", **SRV, **fields}


def _imported(
    original: dict[str, Any], *, kind: str = "claude-desktop", pruned: bool = False, **fields: Any
) -> dict[str, Any]:
    """An upstream imported from the client *kind* names."""
    origin: dict[str, Any] = {
        "source": {"kind": kind, "pruned": pruned},
        "imported_at": "2026-12-25T00:00:00Z",
        "original": original,
    }
    return _upstream(origin=origin, **fields)


def _log() -> Path:
    return Path.home() / ".memtomem" / "pruned_upstreams.json"


def _mms(*args: object, stdin: str | None = None) -> Result:
    return CliRunner().invoke(cli, [str(a) for a in args], input=stdin)


def _document(result: Result) -> dict[str, Any]:
    """The one JSON document on stdout, parsed as a strict parser would."""

    def refuse(literal: str) -> NoReturn:
        raise AssertionError(f"not JSON: {literal}")

    document: dict[str, Any] = json.loads(result.stdout, parse_constant=refuse)
    return document


def _refused(result: Result, path: Path, before: bytes, field: str) -> None:
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert path.read_bytes() == before
    assert REASON in result.output
    assert f"at {field} " in result.output


# ---------------------------------------------------------------- proxy config


MUTATORS = [
    ["add", "new", "--command", "echo", "--prefix", "nw"],
    ["remove", "srv", "--yes"],
    ["surfacing", "srv", "off"],
    ["gateway", "mode", "review", "--apply"],
]
MUTATOR_IDS = ["add", "remove-another", "surfacing", "gateway"]


@UNWRITABLE
@pytest.mark.parametrize("argv", MUTATORS, ids=MUTATOR_IDS)
def test_a_command_does_not_rewrite_the_proxy_config(sandbox, argv, number):
    document = {"x": {"n": NUMBER}, "upstream_servers": {"srv": _upstream()}}
    path, before = _config(sandbox, document, number)
    _refused(_mms(*argv, "--config", path), path, before, "x.n")


@WRITABLE
@pytest.mark.parametrize("argv", MUTATORS, ids=MUTATOR_IDS)
def test_a_number_json_can_carry_is_kept(sandbox, argv, number):
    document = {"n": NUMBER, "upstream_servers": {"srv": _upstream()}}
    path, _ = _config(sandbox, document, number)
    result = _mms(*argv, "--config", path)
    assert result.exit_code == 0, result.output
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["n"] == json.loads(number)
    servers = written["upstream_servers"]
    changed = {
        "add": "new" in servers,
        "remove": "srv" not in servers,
        "surfacing": servers.get("srv", {}).get("surfacing_enabled") is False,
        "gateway": written.get("exposure") == {"profile": "review"},
    }
    assert [name for name, done in changed.items() if done] == [argv[0]]


@pytest.mark.parametrize("argv", MUTATORS[:2], ids=MUTATOR_IDS[:2])
def test_the_json_document_names_the_file_and_the_field(sandbox, argv):
    path, before = _config(
        sandbox, {"x": [0, {"n": NUMBER}], "upstream_servers": {"srv": _upstream()}}
    )
    result = _mms(*argv, "--json", "--config", path)
    _refused(result, path, before, "x[1].n")
    document = _document(result)
    assert (document["ok"], document["error"]) == (False, "config_write_failed")
    assert document["path"] == str(path.resolve())
    assert REASON in document["message"] and str(path.resolve()) in document["message"]


def test_removing_the_entry_that_holds_the_number_works(sandbox):
    path, _ = _config(sandbox, {"upstream_servers": {"srv": _upstream(n=NUMBER)}})
    result = _mms("remove", "srv", "--yes", "--config", path)
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text(encoding="utf-8"))["upstream_servers"] == {}


@AS_JSON
@pytest.mark.parametrize(
    ("block", "value"),
    [
        ("env", {"TOKEN": {"private-canary": NUMBER}}),
        ("headers", {"private-canary": NUMBER}),
        ("args", ["--api-key", {"private-canary": NUMBER}]),
        ("args", {"--api-key=private-canary": NUMBER}),
    ],
)
def test_the_field_stops_where_a_secret_can_start(sandbox, block, value, as_json):
    servers = {"srv": _upstream(**{block: value})}
    path, before = _config(sandbox, {"upstream_servers": servers})
    args = ["add", "new", "--command", "echo", "--prefix", "nw", "--config", path]
    result = _mms(*args, *(["--json"] if as_json else []))
    _refused(result, path, before, f"upstream_servers.srv.{block}")
    assert "private-canary" not in result.output


def test_a_control_character_in_a_field_is_escaped_on_the_terminal(sandbox):
    path, before = _config(sandbox, {"a\x1bb": NUMBER, "upstream_servers": {}})
    result = _mms("add", "new", "--command", "echo", "--prefix", "nw", "--config", path)
    _refused(result, path, before, "a\\u001Bb")
    assert "\x1b" not in result.output


# ----------------------------------------------- refused before anything starts


@pytest.mark.parametrize("bulk", [False, True], ids=["add", "import"])
def test_no_server_is_probed_for_a_config_that_cannot_be_written(sandbox, monkeypatch, bulk):
    probed: list[object] = []

    async def probe(servers: object, _timeout: object) -> NoReturn:
        probed.append(servers)
        raise RuntimeError("probed")

    monkeypatch.setattr(proxy_mod, "_probe_servers", probe)
    _desktop(sandbox, {"new": SRV})
    path, before = _config(sandbox, {"n": NUMBER, "upstream_servers": {}})
    args = ["--import", "--all"] if bulk else ["new", "--command", "echo", "--prefix", "nw"]
    result = _mms("add", *args, "--validate", "--config", path)
    assert probed == []
    _refused(result, path, before, "n")


def test_tune_leaves_no_backup(sandbox):
    from memtomem_stm.proxy.metrics import CallMetrics
    from memtomem_stm.proxy.metrics_store import MetricsStore

    db = sandbox / "metrics.db"
    path, before = _config(
        sandbox,
        {"n": NUMBER, "metrics": {"db_path": str(db)}, "upstream_servers": {"srv": _upstream()}},
    )
    store = MetricsStore(db)
    store.initialize()
    for i in range(6):
        store.record(
            CallMetrics(
                server="srv",
                tool="big_tool",
                original_chars=30000,
                compressed_chars=8000,
                cleaned_chars=30000,
                compression_strategy="truncate",
                ratio_violation=i < 4,
            )
        )
    store.close()
    assert "big_tool" in _mms("tune", "--config", path).output  # there is something to apply

    _refused(_mms("tune", "--apply", "--yes", "--config", path), path, before, "n")
    assert list(sandbox.glob("*.bak-*")) == []


@AS_JSON
def test_project_route_leaves_no_backup(sandbox, as_json):
    server = state.RegistryServer(command="g", prefix="gh")
    state.save_registry(state.RegistryConfig(servers={"github": server}))
    runner = CliRunner()
    assert runner.invoke(project_group, ["init"]).exit_code == 0
    assert runner.invoke(project_group, ["enable", "github"]).exit_code == 0
    path, before = _config(sandbox, {"n": NUMBER, "upstream_servers": {}})
    argv = ["route", "--config", str(path), "--apply", *(["--json"] if as_json else [])]
    result = runner.invoke(project_group, argv)
    _refused(result, path, before, "n")
    if as_json:
        assert _document(result)["error"] == "config_write_failed"
    assert list(sandbox.glob("*.bak-*")) == []


# ---------------------------------------------------------------------- import


@UNWRITABLE
@AS_JSON
def test_init_does_not_import_an_entry_that_holds_the_number(sandbox, number, as_json):
    desktop, before = _desktop(sandbox, {"srv": {**SRV, "timeout": NUMBER}}, number)
    path = sandbox / "stm.json"
    args = ["init", "--no-validate", "--client", "json", "--prune-originals", "--config", path]
    result = _mms(*args, *(["--json"] if as_json else []), stdin="all\n\n")
    _refused(result, desktop, before, "timeout")
    assert "'srv' in Claude Desktop" in result.output
    assert not path.exists() and not _log().exists()
    assert not Path(".mcp.json").exists()
    if as_json:
        document = _document(result)
        assert (document["ok"], document["error"]) == (False, "setup_failed")


@UNWRITABLE
@AS_JSON
def test_add_import_does_not_import_an_entry_that_holds_the_number(sandbox, number, as_json):
    servers = {"ok": {"command": "other-server"}, "srv": {**SRV, "x": [{"n": NUMBER}]}}
    desktop, before = _desktop(sandbox, servers, number)
    path, config = _config(sandbox, {"upstream_servers": {}})
    args = ["add", "--import", "--all", "--prune", "--config", path]
    result = _mms(*args, *(["--json"] if as_json else []))
    _refused(result, desktop, before, "x[0].n")
    assert path.read_bytes() == config and not _log().exists()
    if as_json:
        document = _document(result)
        assert (document["ok"], document["error"]) == (False, "origin_number_unwritable")
        assert document["names"] == ["srv"]


def test_the_json_document_of_an_import_carries_raw_names(sandbox):
    _desktop(sandbox, {"s\x1bv": {**SRV, "a\x1bb": NUMBER}})
    path, _ = _config(sandbox, {"upstream_servers": {}})
    result = _mms("add", "--import", "--all", "--json", "--config", path)
    message = _document(result)["message"]
    assert "'s\x1bv' in Claude Desktop" in message and "at a\x1bb " in message
    assert "'s\\u001Bv' in Claude Desktop" in result.stderr and "at a\\u001Bb " in result.stderr
    assert "\x1b" not in result.stderr


def test_a_duplicate_that_holds_the_number_is_imported_and_stays(sandbox, claude_calls):
    """Only the winner's entry is recorded, so only its removal has an exact copy."""
    _write(Path.home() / ".claude.json", {"mcpServers": {"srv": SRV}})
    desktop, before = _desktop(sandbox, {"srv": {**SRV, "timeout": NUMBER}})
    path, _ = _config(sandbox, {"upstream_servers": {}})
    result = _mms("add", "--import", "--all", "--prune", "--json", "--config", path)
    assert result.exit_code == 0, result.output
    prune = _document(result)["prune"]
    assert [row["source"] for row in prune["pruned"]] == ["Claude Code (user)"]
    assert [row["source"] for row in prune["failed"]] == ["Claude Desktop"]
    assert REASON in prune["failed"][0]["error"]
    assert desktop.read_bytes() == before
    assert [argv[2] for argv in claude_calls if argv[2] == "remove"] == ["remove"]
    rows = json.loads(_log().read_text(encoding="utf-8"))["entries"]
    assert [row["source"]["kind"] for row in rows] == ["claude-user"]


# ----------------------------------------------------------------------- prune


@UNWRITABLE
def test_prune_keeps_an_entry_it_cannot_back_up_exactly(sandbox, number):
    desktop, before = _desktop(sandbox, {"srv": {**SRV, "timeout": NUMBER}}, number)
    path, config = _config(sandbox, {"upstream_servers": {"srv": _upstream()}})
    result = _mms("prune", "srv", "--yes", "--config", path)
    _refused(result, desktop, before, "timeout")
    assert "keep a copy" in result.output
    assert path.read_bytes() == config and not _log().exists()


def test_prune_changes_no_client_when_it_could_not_record_it(sandbox):
    desktop, before = _desktop(sandbox, {"srv": SRV})
    path, config = _config(sandbox, {"n": NUMBER, "upstream_servers": {"srv": _imported(SRV)}})
    _refused(_mms("prune", "srv", "--yes", "--config", path), desktop, before, "n")
    assert path.read_bytes() == config and not _log().exists()


@pytest.mark.parametrize("entry", [_upstream(), _imported(SRV, pruned=True)], ids=["none", "done"])
def test_prune_that_records_nothing_ignores_the_proxy_config(sandbox, entry):
    desktop, _ = _desktop(sandbox, {"srv": SRV})
    path, config = _config(sandbox, {"n": NUMBER, "upstream_servers": {"srv": entry}})
    result = _mms("prune", "srv", "--yes", "--config", path)
    assert result.exit_code == 0, result.output
    assert json.loads(desktop.read_text(encoding="utf-8")) == {"mcpServers": {}}
    assert path.read_bytes() == config


def test_a_row_prune_refuses_does_not_stop_the_other_rows(sandbox, claude_calls):
    """The refused row is the only one the proxy config would have recorded."""
    other = {"command": "other-server"}
    _write(Path.home() / ".claude.json", {"mcpServers": {"other": other}})
    desktop, before = _desktop(sandbox, {"srv": {**SRV, "timeout": NUMBER}})
    upstreams = {"srv": _imported(SRV), "other": {**other, "prefix": "o", "transport": "stdio"}}
    path, config = _config(sandbox, {"n": NUMBER, "upstream_servers": upstreams})
    result = _mms("prune", "--all", "--yes", "--json", "--config", path)
    assert result.exit_code == 1, result.output
    document = _document(result)
    assert [row["name"] for row in document["pruned"]] == ["other"]
    assert [row["name"] for row in document["failed"]] == ["srv"]
    assert desktop.read_bytes() == before and path.read_bytes() == config


def test_a_log_an_earlier_version_wrote_does_not_block_a_prune(sandbox):
    desktop, _ = _desktop(sandbox, {"srv": SRV})
    path, _ = _config(sandbox, {"upstream_servers": {"srv": _upstream()}})
    _log().parent.mkdir(parents=True, exist_ok=True)
    old = {"name": "old", "original": {"timeout": NUMBER}}
    _write(_log(), {"schema_version": 1, "entries": [old]}, "Infinity")
    result = _mms("prune", "srv", "--yes", "--config", path)
    assert result.exit_code == 0, result.output
    assert json.loads(desktop.read_text(encoding="utf-8")) == {"mcpServers": {}}
    rows = json.loads(_log().read_text(encoding="utf-8"))["entries"]
    assert [row["name"] for row in rows] == ["old", "srv"]


@pytest.mark.parametrize("command", ["prune", "eject"])
def test_json_without_consent_still_asks_for_it(sandbox, command):
    _desktop(sandbox, {"srv": SRV} if command == "prune" else {})
    path, before = _config(sandbox, {"n": NUMBER, "upstream_servers": {"srv": _imported(SRV)}})
    result = _mms(command, "srv", "--json", "--config", path)
    assert result.exit_code == 2, result.output
    assert _document(result)["error"] == "confirmation_required"
    assert path.read_bytes() == before


# ----------------------------------------------------------------------- eject


EJECT_FLAGS = pytest.mark.parametrize("flags", [["--yes"], ["--yes", "--keep"], ["--dry-run"]])


def _eject_refused(sandbox, claude_calls, entry, field, *args: str) -> None:
    desktop, host = _desktop(sandbox, {})
    path, before = _config(sandbox, {"upstream_servers": {"srv": entry}})
    result = _mms("eject", "srv", *args, "--config", path)
    _refused(result, path, before, field)
    assert "cannot eject" in result.output
    assert desktop.read_bytes() == host
    assert "add-json" not in result.output and '"command"' not in result.output
    as_json = _mms("eject", "srv", *args, "--json", "--config", path)
    assert as_json.exit_code == 1, as_json.output
    assert REASON in _document(as_json)["plan"][0]["error"]
    assert claude_calls == []


@EJECT_FLAGS
@pytest.mark.parametrize("kind", ["claude-desktop", "claude-user"])
def test_eject_does_not_restore_another_value(sandbox, claude_calls, kind, flags):
    entry = _imported({**SRV, "timeout": NUMBER}, kind=kind)
    _eject_refused(sandbox, claude_calls, entry, "origin.original.timeout", *flags)


def test_eject_to_claude_code_does_call_its_cli(sandbox, claude_calls):
    """The control for ``claude_calls == []``: without the number the CLI is asked."""
    servers = {"srv": _imported(SRV, kind="claude-user")}
    path, _ = _config(sandbox, {"upstream_servers": servers})
    _mms("eject", "srv", "--yes", "--config", path)
    assert [argv[2] for argv in claude_calls] == ["add-json"]


@EJECT_FLAGS
@pytest.mark.parametrize(
    ("entry", "field"),
    [
        (_upstream(env={"X": NUMBER}), "env"),
        (_upstream(args=["serve", NUMBER]), "args"),
        (
            {"prefix": "s", "transport": "sse", "url": "http://x/", "headers": {"X": NUMBER}},
            "headers",
        ),
        ({"prefix": "s", "transport": NUMBER, "url": "http://x/"}, "transport"),
    ],
    ids=["env", "args", "headers", "transport"],
)
@pytest.mark.parametrize("to", ["claude-desktop", "claude-user"])
def test_eject_does_not_restore_the_number_as_text(sandbox, claude_calls, entry, field, to, flags):
    """The rebuilt entry holds strings, so the number would become ``"inf"``."""
    flags = [*flags, "--allow-argv-secrets"]  # that refusal must not stand in for this one
    _eject_refused(sandbox, claude_calls, entry, field, "--to", to, *flags)


def test_eject_ignores_a_field_the_transport_does_not_use(sandbox):
    path, _ = _config(sandbox, {"upstream_servers": {"srv": _upstream(headers={"X": NUMBER})}})
    result = _mms("eject", "srv", "--to", "claude-desktop", "--yes", "--config", path)
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text(encoding="utf-8"))["upstream_servers"] == {}


@AS_JSON
def test_eject_changes_no_client_when_the_entry_could_not_be_removed(sandbox, as_json):
    desktop, host = _desktop(sandbox, {})
    path, before = _config(sandbox, {"n": NUMBER, "upstream_servers": {"srv": _imported(SRV)}})
    args = ["eject", "srv", "--yes", "--config", path]
    result = _mms(*args, *(["--json"] if as_json else []))
    _refused(result, path, before, "n")
    assert desktop.read_bytes() == host
    if as_json:
        assert _document(result)["error"] == "config_write_failed"


def test_eject_keep_ignores_the_proxy_config(sandbox):
    path, before = _config(sandbox, {"n": NUMBER, "upstream_servers": {"srv": _imported(SRV)}})
    result = _mms("eject", "srv", "--yes", "--keep", "--config", path)
    assert result.exit_code == 0, result.output
    assert path.read_bytes() == before
    desktop = json.loads((sandbox / "desktop.json").read_text(encoding="utf-8"))
    assert desktop["mcpServers"]["srv"] == SRV


def test_ejecting_the_only_entry_that_holds_the_number_works(sandbox):
    path, _ = _config(sandbox, {"upstream_servers": {"srv": _imported(SRV, note=NUMBER)}})
    result = _mms("eject", "srv", "--yes", "--config", path)
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text(encoding="utf-8"))["upstream_servers"] == {}


@pytest.mark.parametrize("names", [("ok", "srv"), ("srv", "ok")])
def test_in_a_batch_that_entry_is_refused_before_any_restore(sandbox, names):
    """If its restore failed it would stay in the text to write."""
    desktop, host = _desktop(sandbox, {})
    servers = {"ok": _imported(SRV, prefix="ok"), "srv": _imported(SRV, note=NUMBER)}
    path, before = _config(sandbox, {"upstream_servers": servers})
    result = _mms("eject", *names, "--yes", "--config", path)
    _refused(result, path, before, "upstream_servers.srv.note")
    assert desktop.read_bytes() == host


# ------------------------------------------------------------------ the walker


INF, NAN = float("inf"), float("nan")


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"a": 1, "b": [1.5, "inf", None, True]}, None),
        (INF, ()),
        ({"a": {"b": [0, [1, NAN]]}, "c": INF}, ("a", "b", 1, 1)),
        ({"a": [], "b": {}, "c": -INF}, ("c",)),
    ],
)
def test_first_nonfinite_path(value, path):
    from memtomem_stm.utils.json_out import first_nonfinite_path

    assert first_nonfinite_path(value) == path


def test_first_nonfinite_path_does_not_recurse():
    from memtomem_stm.utils.json_out import first_nonfinite_path

    value: Any = INF
    for _ in range(100_000):
        value = [value]
    found = first_nonfinite_path(value)
    while isinstance(value, list):  # taken apart here, not by a recursive dealloc
        value = value.pop()
    assert found is not None and len(found) == 100_000

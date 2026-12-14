"""``mms`` commands read a config path the OS cannot examine as unreadable (#1654).

#1638 taught the shared loader and ``mms config validate`` to ask the OS about
the path as written: a path it cannot examine is ``unreadable``. The commands
that resolve the path themselves raised instead (``resolve()`` of a symlink
loop on 3.12) or, on 3.13+, where ``exists()`` swallows the loop, reported the
file as missing — and ``add`` went on to try to create it.

The fixture is ``loop/proxy.json`` with ``loop`` a symlink to itself: ``stat``
fails with ``ELOOP`` on every version, ``resolve()`` raises on 3.12 only.

A ``..`` the OS cannot step through is the same failure (#1719): the server
reads ``nope/../proxy.json`` as missing, while ``resolve()`` drops the ``..``
and the commands read and wrote the sibling.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import set_home

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink layouts")

pytestmark = posix_only


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    return home


@pytest.fixture
def looping(tmp_path: Path, home: Path) -> Path:
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    return loop / "proxy.json"


def _sibling(root: Path) -> Path:
    sibling = root / "proxy.json"
    sibling.write_text(
        json.dumps({"enabled": True, "upstream_servers": {"keep": {"command": "x"}}})
    )
    return sibling


# Spellings the commands cannot use: the OS cannot examine the first, and the
# other two have a ``..`` after a component the OS cannot reach, which
# ``resolve()`` drops lexically (#1719) — onto the looping path, and onto a
# readable sibling the server never reads through this spelling.
_UNUSABLE = ["loop", "dotdot-to-loop", "dotdot-to-sibling"]


@pytest.fixture(params=_UNUSABLE)
def unusable(request: pytest.FixtureRequest, tmp_path: Path, looping: Path) -> Path:
    if request.param == "loop":
        return looping
    if request.param == "dotdot-to-loop":
        return tmp_path / "absent" / ".." / "loop" / "proxy.json"
    _sibling(tmp_path)
    return tmp_path / "nope" / ".." / "proxy.json"


def _tree(root: Path) -> set[str]:
    """Files outside HOME (where the mutators' write lock lives)."""
    return {
        str(p.relative_to(root))
        for p in root.rglob("*")
        if not p.is_symlink() and p.relative_to(root).parts[0] != "home"
    }


# Each command with the arguments that take it past option parsing to its
# config path. ``init`` and ``register`` are the setup commands (their own
# ``--json`` document, checked separately below).
_COMMANDS: dict[str, list[str]] = {
    "status": ["status"],
    "list": ["list"],
    "health": ["health", "--timeout", "1"],
    "tune": ["tune"],
    "prune": ["prune", "--all", "--dry-run"],
    "remove": ["remove", "foo", "--yes"],
    "eject": ["eject", "foo", "--dry-run"],
    "add": ["add", "foo", "--command", "echo", "--prefix", "foo"],
    "add-import": ["add", "--import", "--all"],
    "register": ["register", "--client", "json"],
    "init": ["init", "--client", "skip", "--no-validate"],
}

_JSON_ACTIONS: dict[str, str] = {
    "status": "status",
    "list": "list",
    "health": "health",
    "tune": "tune",
    "prune": "prune",
    "remove": "remove",
    "eject": "eject",
    "add": "add",
    "add-import": "add",
}


@pytest.mark.parametrize("name", sorted(_COMMANDS))
def test_command_reports_a_read_failure(name: str, unusable: Path, tmp_path: Path) -> None:
    before = _tree(tmp_path)
    sibling = tmp_path / "proxy.json"
    original = sibling.read_bytes() if sibling.exists() else None
    result = CliRunner().invoke(cli, [*_COMMANDS[name], "--config", str(unusable)], input="")

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "Failed to read" in result.stderr
    assert "not found" not in result.output.lower()
    if ".." in unusable.parts:
        # The OS's refusal at ``absent/..``/``nope/..``, not 3.12's ``resolve()``
        # raising on the loop it would have walked into.
        assert ": FileNotFoundError" in result.stderr
    assert _tree(tmp_path) == before
    if original is not None:
        assert sibling.read_bytes() == original


@pytest.mark.parametrize("name", sorted(_JSON_ACTIONS))
def test_json_failure_document_is_config_unreadable(name: str, unusable: Path) -> None:
    args = [*_COMMANDS[name], "--json", "--config", str(unusable)]
    result = CliRunner().invoke(cli, args, input="")

    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["action"] == _JSON_ACTIONS[name]
    assert document["ok"] is False
    assert document["error"] == "config_unreadable"
    # The spelling as given, never the file ``resolve()`` would have picked.
    assert document["path"] == str(unusable)
    if ".." in unusable.parts:
        # The OS's refusal at ``absent/..``/``nope/..`` — not 3.12's
        # ``resolve()`` raising on the loop it would have walked into.
        assert document["message"].endswith(": FileNotFoundError")
    assert "Error:" in result.stderr


def _setup_document(result) -> dict:
    # The setup wrapper captures the command's stderr; stdout is the document.
    assert result.exit_code == 1, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is False
    for key in ("action", "config_path", "servers", "client"):
        assert key in document
    return document


@pytest.mark.parametrize("name", ["init", "register"])
def test_setup_json_document_is_config_unreadable(name: str, unusable: Path) -> None:
    config = str(unusable)
    result = CliRunner().invoke(cli, [*_COMMANDS[name], "--json", "--config", config], input="")

    document = _setup_document(result)
    assert document["action"] == name
    assert document["error"] == "config_unreadable"
    assert document["message"].startswith(f"Failed to read {config}: ")
    if ".." in unusable.parts:
        assert document["message"].endswith(": FileNotFoundError")
    assert document["config_path"] == config


@pytest.mark.parametrize("name", ["init", "register"])
def test_setup_json_document_for_an_unknown_user(name: str, home: Path) -> None:
    config = "~nosuchuser_1654/proxy.json"
    result = CliRunner().invoke(cli, [*_COMMANDS[name], "--json", "--config", config], input="")

    document = _setup_document(result)
    assert document["action"] == name
    assert document["error"] == "config_unreadable"
    assert document["message"].startswith("Failed to read ")
    assert document["config_path"] == config


def test_setup_error_comes_from_the_command_not_a_second_look(
    looping: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper's own reading of the path fills in metadata only."""
    real = proxy_mod._cli_config_reading
    calls = {"n": 0}

    def first_fails_then_absent(path: Path):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(path)
        return tmp_path / "elsewhere.json", False, None

    monkeypatch.setattr(proxy_mod, "_cli_config_reading", first_fails_then_absent)
    result = CliRunner().invoke(
        cli, ["register", "--client", "json", "--json", "--config", str(looping)]
    )

    document = _setup_document(result)
    assert calls["n"] == 2
    assert document["error"] == "config_unreadable"


def test_resolve_failure_after_a_successful_stat_stops_before_io(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "proxy.json"
    config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
    original = config.read_bytes()
    real_resolve = Path.resolve

    def resolve(self: Path, *args, **kwargs):
        if self == config:
            raise RuntimeError("resolution refused")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    result = CliRunner().invoke(
        cli,
        ["add", "foo", "--command", "echo", "--prefix", "foo", "--json", "--config", str(config)],
    )

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "config_unreadable"
    assert config.read_bytes() == original

    # The shared loader reads this spelling; stats still reports the failed check.
    stats = CliRunner().invoke(cli, ["stats", "--json", "--config", str(config)])
    assert stats.exit_code == 0, stats.output
    assert json.loads(stats.stdout)["config_status"] == "invalid"


def test_doctor_fails_the_config_check_as_unexaminable(looping: Path) -> None:
    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(looping)])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    report = json.loads(result.stdout)
    (check,) = [c for c in report["checks"] if c["id"] == "config_file"]
    assert check["status"] == "FAIL"
    assert check["detail"].startswith("cannot be examined: ")
    assert "mms config validate" in check["next_action"]
    assert not [c for c in report["checks"] if c["id"] == "config_json"]


def test_stats_labels_the_config_invalid(looping: Path) -> None:
    result = CliRunner().invoke(cli, ["stats", "--json", "--config", str(looping)])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["config_status"] == "invalid"


def test_stats_reports_unexaminable_metrics_db_paths(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``~/.memtomem`` a symlink to itself: the DB readers behind ``stats``
    report the path as unreadable instead of a traceback (#1718). ``resolve()``
    raises for the loop on 3.12 only, so it is made to raise here too."""
    data_dir = home / ".memtomem"
    data_dir.symlink_to(data_dir)
    real_resolve = Path.resolve

    def resolve(self: Path, *args, **kwargs):
        if self.is_relative_to(data_dir):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    result = CliRunner().invoke(cli, ["stats", "--json"])

    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["compression"]["error"] == "RuntimeError"
    assert report["cache"]["error"] == "RuntimeError"


def test_init_with_an_unresolvable_default_path_still_names_its_own_config(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = proxy_mod._DEFAULT_CONFIG.expanduser()
    assert default.is_relative_to(home)
    real_resolve = Path.resolve
    hits = {"n": 0}

    def resolve(self: Path, *args, **kwargs):
        if self == default:
            hits["n"] += 1
            raise RuntimeError("Symlink loop")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    config = tmp_path / "other.json"
    result = CliRunner().invoke(
        cli,
        ["init", "--demo", "--no-validate", "--client", "skip", "--config", str(config)],
        input="",
    )

    assert result.exit_code == 0, result.output
    assert hits["n"] >= 1
    assert "Manage this config:" in result.output
    assert config.exists()


# A ``..`` the OS cannot step through (#1719). The server reads such a spelling
# as missing; the commands used to read and write the sibling ``resolve()``
# drops onto, which the server never reads through it. They now refuse it.

_ADD = ["add", "foo", "--command", "echo", "--prefix", "foo"]
_INIT_DEMO = ["init", "--demo", "--no-validate", "--client", "skip"]


def test_add_refuses_a_lexical_sibling(tmp_path: Path, home: Path) -> None:
    sibling = _sibling(tmp_path)
    original = sibling.read_bytes()
    spelled = tmp_path / "nope" / ".." / "proxy.json"

    result = CliRunner().invoke(cli, [*_ADD, "--json", "--config", str(spelled)])

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "config_unreadable"
    assert sibling.read_bytes() == original


def test_init_refuses_a_lexical_sibling(tmp_path: Path, home: Path) -> None:
    sibling = _sibling(tmp_path)
    original = sibling.read_bytes()
    spelled = tmp_path / "nope" / ".." / "proxy.json"

    result = CliRunner().invoke(
        cli, ["init", "--client", "skip", "--no-validate", "--config", str(spelled)], input=""
    )

    assert result.exit_code == 1, result.output
    assert f"Failed to read {spelled}" in result.stderr
    assert "config already exists" not in result.output
    assert sibling.read_bytes() == original


def test_init_does_not_create_a_file_the_spelling_cannot_reach(tmp_path: Path, home: Path) -> None:
    spelled = tmp_path / "nope" / ".." / "fresh.json"

    result = CliRunner().invoke(cli, [*_INIT_DEMO, "--config", str(spelled)], input="")

    assert result.exit_code == 1, result.output
    assert "Failed to read" in result.stderr
    assert not (tmp_path / "fresh.json").exists()


@pytest.mark.parametrize("via", ["link", "sub/../link"])
def test_a_dangling_link_whose_target_steps_out_of_a_missing_dir(
    via: str, tmp_path: Path, home: Path
) -> None:
    sibling = _sibling(tmp_path)
    original = sibling.read_bytes()
    (tmp_path / "sub").mkdir()
    (tmp_path / "link").symlink_to(Path("nope") / ".." / "proxy.json")
    spelled = tmp_path / via

    status = CliRunner().invoke(cli, ["status", "--json", "--config", str(spelled)])
    add = CliRunner().invoke(cli, [*_ADD, "--json", "--config", str(spelled)])

    assert status.exit_code == 1, status.output
    assert json.loads(status.stdout)["error"] == "config_unreadable"
    assert add.exit_code == 1, add.output
    assert json.loads(add.stdout)["error"] == "config_unreadable"
    assert sibling.read_bytes() == original


def test_a_file_component_before_dotdot(tmp_path: Path, home: Path) -> None:
    sibling = _sibling(tmp_path)
    original = sibling.read_bytes()
    (tmp_path / "f").write_text("not a directory")
    spelled = tmp_path / "f" / ".." / "proxy.json"

    result = CliRunner().invoke(cli, [*_ADD, "--json", "--config", str(spelled)])

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "config_unreadable"
    assert sibling.read_bytes() == original


def test_doctor_fails_the_config_check_for_a_lexical_sibling(tmp_path: Path, home: Path) -> None:
    _sibling(tmp_path)
    spelled = tmp_path / "nope" / ".." / "proxy.json"

    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(spelled)])

    report = json.loads(result.stdout)
    (check,) = [c for c in report["checks"] if c["id"] == "config_file"]
    assert check["status"] == "FAIL"
    assert check["detail"].startswith("cannot be examined: ")


# Controls: an examinable path reads exactly as before.


def test_reachable_dotdot_is_still_the_file_add_updates(tmp_path: Path, home: Path) -> None:
    sibling = _sibling(tmp_path)
    (tmp_path / "sub").mkdir()
    spelled = tmp_path / "sub" / ".." / "proxy.json"

    result = CliRunner().invoke(cli, [*_ADD, "--config", str(spelled)])

    assert result.exit_code == 0, result.output
    assert set(json.loads(sibling.read_text())["upstream_servers"]) == {"keep", "foo"}


def test_dangling_link_to_a_new_file_is_still_created(tmp_path: Path, home: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "link").symlink_to(Path("sub") / "new.json")

    result = CliRunner().invoke(cli, [*_INIT_DEMO, "--config", str(tmp_path / "link")], input="")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "sub" / "new.json").exists()


def test_dotdot_after_a_symlinked_dir_is_its_physical_parent(tmp_path: Path, home: Path) -> None:
    (tmp_path / "sub" / "inner").mkdir(parents=True)
    (tmp_path / "dl").symlink_to(Path("sub") / "inner")
    spelled = tmp_path / "dl" / ".." / "new.json"

    result = CliRunner().invoke(cli, [*_INIT_DEMO, "--config", str(spelled)], input="")

    assert result.exit_code == 0, result.output
    assert (tmp_path / "sub" / "new.json").exists()
    assert not (tmp_path / "new.json").exists()


def test_readable_and_absent_paths_keep_their_resolved_spelling(tmp_path: Path, home: Path) -> None:
    absent = tmp_path / "absent.json"
    result = CliRunner().invoke(cli, ["status", "--json", "--config", str(absent)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"error": "config_not_found", "path": str(absent.resolve())}

    (tmp_path / "sub").mkdir()
    spelled = tmp_path / "sub" / ".." / "absent.json"
    stats = CliRunner().invoke(cli, ["stats", "--json", "--config", str(spelled)])
    assert stats.exit_code == 0, stats.output
    report = json.loads(stats.stdout)
    assert report["config_status"] == "missing"
    assert report["config_path"] == str(absent.resolve())

    present = tmp_path / "proxy.json"
    present.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
    doctor = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(present)])
    (check,) = [c for c in json.loads(doctor.stdout)["checks"] if c["id"] == "config_file"]
    assert check["status"] == "PASS"
    assert check["detail"].startswith(f"{present.resolve()} ")

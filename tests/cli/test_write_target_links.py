"""A project file that is a symlink the OS cannot follow is not written through.

``absent/../../home/f`` with ``absent`` missing opens nothing, so the file reads
as absent, while ``resolve()`` drops ``absent/..`` as text and names the real
``f``. A write that trusted both would replace a file outside the project.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli
from memtomem_stm.utils.fileio import atomic_write_text

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symlink needs a privilege"
)
KEPT = "not the project's file\n"


@pytest.fixture
def outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A file outside the project, which is the current directory."""
    path = tmp_path / "home" / "notes"
    path.parent.mkdir()
    path.write_text(KEPT, encoding="utf-8")
    (tmp_path / "project").mkdir()
    monkeypatch.chdir(tmp_path / "project")
    return path


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "stm.json"
    path.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("target", ["absent/../../home/notes", "file/../../home/notes"])
def test_atomic_write_refuses_and_creates_nothing(outside, target):
    Path("file").write_text("x", encoding="utf-8")
    Path("link").symlink_to(target)
    before = sorted(p.name for p in outside.parent.iterdir())
    with pytest.raises((FileNotFoundError, NotADirectoryError)):
        atomic_write_text(Path("link"), "new")
    assert outside.read_text(encoding="utf-8") == KEPT
    assert sorted(p.name for p in outside.parent.iterdir()) == before
    assert Path("link").is_symlink()
    assert sorted(p.name for p in Path(".").iterdir()) == ["file", "link"]


def test_atomic_write_refuses_a_spelling_without_a_link(outside):
    with pytest.raises(FileNotFoundError):
        atomic_write_text(Path("absent") / ".." / ".." / "home" / "notes", "new")
    assert outside.read_text(encoding="utf-8") == KEPT
    assert not Path("absent").exists()


def test_atomic_write_still_follows_links_the_os_can(outside):
    """Controls: an existing target, one not there yet, and a ``..`` that works."""
    Path("sub").mkdir()
    Path("existing").symlink_to("../home/notes")
    Path("fresh").symlink_to("sub/new")
    atomic_write_text(Path("existing"), "a")
    atomic_write_text(Path("fresh"), "b")
    atomic_write_text(Path("sub") / ".." / "plain", "c")
    assert outside.read_text(encoding="utf-8") == "a"
    assert Path("sub/new").read_text(encoding="utf-8") == "b"
    assert Path("plain").read_text(encoding="utf-8") == "c"
    assert Path("existing").is_symlink() and Path("fresh").is_symlink()


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_register_json_refuses(outside, config, json_mode):
    Path(".mcp.json").symlink_to("absent/../../home/notes")
    args = ["register", "--client", "json", "--config", str(config)]
    result = CliRunner().invoke(cli, [*args, *(["--json"] if json_mode else [])])
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    told = json.loads(result.stdout)["message"] if json_mode else result.output
    assert ".mcp.json is a link that cannot be followed (FileNotFoundError)" in told
    assert outside.read_text(encoding="utf-8") == KEPT


@pytest.mark.parametrize("registered", [True, False], ids=["replacement", "first"])
def test_register_claude_refuses_the_fallback(outside, config, monkeypatch, registered):
    """A replacement is refused before the remove, a first one when it falls back."""
    verbs: list[str] = []

    def claude(argv, timeout=5, **_kwargs):  # noqa: ANN001, ANN003, ANN202
        verbs.append(argv[2])
        rc = {"get": 0 if registered else 1, "add": 1}.get(argv[2], 0)
        return subprocess.CompletedProcess(argv, rc, "", "")

    monkeypatch.setattr(proxy_mod, "_run_claude_mcp", claude)
    Path(".mcp.json").symlink_to("absent/../../home/notes")
    args = ["register", "--client", "claude", "--replace-registration", "--config", str(config)]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert verbs == (["get"] if registered else ["get", "get", "add"])
    assert "is a link that cannot be followed" in result.output
    assert outside.read_text(encoding="utf-8") == KEPT


def test_project_init_refuses(outside, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    Path(".mms").mkdir()
    Path(".mms/project.toml").symlink_to("absent/../../../home/notes")
    result = CliRunner().invoke(cli, ["project", "init"])
    assert result.exit_code == 1, result.output
    assert "the file was not replaced by this write" in result.output
    assert outside.read_text(encoding="utf-8") == KEPT

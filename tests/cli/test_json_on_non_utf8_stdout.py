"""A ``--json`` document reaches a stdout that is not UTF-8 (#1872).

A redirected stdout on Windows can be cp1252, and a server or tool name can
hold any character. The document used to be written with that character raw:
``UnicodeEncodeError`` and no document on a strict stream, another character
on a lossy one. It is now ASCII there, and parses to the same value.

Each command also runs under the default UTF-8 runner. That run is the
positive control: the raw name is in its output, so the cp1252 run of the same
command had a character cp1252 cannot encode to write.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from memtomem_stm.cli.proxy import cli
from memtomem_stm.proxy.metrics import CallMetrics
from memtomem_stm.proxy.metrics_store import MetricsStore
from memtomem_stm.proxy.selection_eval import builtin_dataset_path

from helpers import set_home

NAME = "문서"


def _config(tmp_path: Path, servers: dict | None = None) -> Path:
    if servers is None:
        servers = {NAME: {"prefix": "docs", "transport": "stdio", "command": "python3", "args": []}}
    path = tmp_path / "proxy.json"
    path.write_text(
        json.dumps({"enabled": True, "upstream_servers": servers}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def _both(argv: list[str], charset: str = "cp1252") -> tuple[Result, Result]:
    return CliRunner().invoke(cli, argv), CliRunner(charset=charset).invoke(cli, argv)


def _document(result: Result) -> dict:
    """The stdout document of a run on a stdout that is not UTF-8."""
    assert result.exit_code == 0, result.exception
    assert result.stdout_bytes.isascii()
    return json.loads(result.stdout_bytes)


def test_list(tmp_path: Path) -> None:
    utf8, cp1252 = _both(["list", "--json", "--config", str(_config(tmp_path))])

    assert NAME.encode() in utf8.stdout_bytes
    document = _document(cp1252)
    assert list(document["servers"]) == [NAME]
    assert document == json.loads(utf8.stdout_bytes)


def test_status(tmp_path: Path) -> None:
    utf8, cp1252 = _both(["status", "--json", "--config", str(_config(tmp_path))])

    assert NAME.encode() in utf8.stdout_bytes
    assert NAME in _document(cp1252)["servers"]


def test_stats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured server puts no name in this document; a recorded call does."""
    set_home(monkeypatch, tmp_path)
    db = tmp_path / ".memtomem" / "proxy_metrics.db"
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

    utf8, cp1252 = _both(["stats", "--json"])

    assert '"tool": "읽기"'.encode() in utf8.stdout_bytes
    by_tool = _document(cp1252)["mcp_strategies"]["by_tool"]
    assert [row["tool"] for row in by_tool] == ["읽기"]


def test_a_command_that_writes_first(tmp_path: Path) -> None:
    """The config is saved before the document is echoed, so a failed echo
    left the caller with no result for a change that was made (#757's shape)."""
    config = _config(tmp_path, {})
    empty = config.read_bytes()
    argv = ["add", NAME, "--prefix", "docs", "--command", "python3", "--json"]
    argv += ["--config", str(config)]

    cp1252 = CliRunner(charset="cp1252").invoke(cli, argv)
    saved = json.loads(config.read_text(encoding="utf-8"))["upstream_servers"]
    config.write_bytes(empty)
    utf8 = CliRunner().invoke(cli, argv)

    assert NAME.encode() in utf8.stdout_bytes
    assert list(saved) == [NAME]
    assert _document(cp1252) == json.loads(utf8.stdout_bytes)


def test_a_document_serialized_outside_cli(tmp_path: Path) -> None:
    """``selection replay`` echoes a report that ``proxy/selection_eval.py``
    serialized, which a search of ``cli/`` for the emitters does not find."""
    dataset = json.loads(builtin_dataset_path().read_text(encoding="utf-8"))
    dataset["dataset_id"] = NAME
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    argv = ["selection", "replay", "--no-telemetry", "--dataset", str(path), "--json"]
    argv += ["--config", str(tmp_path / "absent.json")]

    utf8, cp1252 = _both(argv)

    assert NAME.encode() in utf8.stdout_bytes
    assert _document(cp1252)["inputs"]["dataset"]["id"] == NAME


def test_a_report_file_stays_readable_whatever_stdout_is(tmp_path: Path) -> None:
    """Only the echoed copy follows stdout; the file is UTF-8 either way."""
    dataset = json.loads(builtin_dataset_path().read_text(encoding="utf-8"))
    dataset["dataset_id"] = NAME
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(dataset), encoding="utf-8")
    output = tmp_path / "report"
    argv = ["selection", "replay", "--no-telemetry", "--dataset", str(path), "--json"]
    argv += ["--config", str(tmp_path / "absent.json"), "--output-dir", str(output)]

    result = CliRunner(charset="cp1252").invoke(cli, argv)

    written = (output / "report.json").read_text(encoding="utf-8")
    assert NAME in written
    assert json.loads(written) == _document(result)


def test_text_the_encoding_could_carry_is_escaped_too(tmp_path: Path) -> None:
    """cp949 encodes this name. No encoding is tried: stdout is UTF-8 or the
    document is ASCII."""
    utf8, cp949 = _both(["list", "--json", "--config", str(_config(tmp_path))], "cp949")

    assert _document(cp949) == json.loads(utf8.stdout_bytes)


@pytest.mark.parametrize("handler", ["cp1252", "cp1252:replace"])
def test_a_real_process(tmp_path: Path, handler: str) -> None:
    """The interpreter's own stdout. Under ``replace`` nothing raised before:
    the name came out as ``??`` with exit 0, which ``CliRunner``'s strict
    stream cannot show."""
    home = tmp_path / "home"
    home.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEMTOMEM_STM_")}
    env.update({"HOME": str(home), "USERPROFILE": str(home), "PYTHONIOENCODING": handler})
    argv = [sys.executable, "-c", "from memtomem_stm.cli.proxy import cli; cli()"]
    argv += ["list", "--json", "--config", str(_config(tmp_path))]

    proc = subprocess.run(argv, capture_output=True, env=env, timeout=60, check=False)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.isascii()
    assert list(json.loads(proc.stdout)["servers"]) == [NAME]

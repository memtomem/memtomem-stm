"""A FIFO at the proxy config path or at ``.mcp.json`` does not block the CLI (#1753).

Three CLI reads opened their file with a plain ``Path.read_text``: the
proxy-config read behind every ``_load``-based command (and ``tune``'s own
first read), ``mms doctor``'s config JSON check, and the ``.mcp.json`` re-read
behind the kept-registration refresh hint. A FIFO with no writer blocked each
one forever. Each case runs in a child (``bounded_outcome``), so a regression
fails the test instead of hanging the suite. The regular-file controls run in
the same harness, so a passing FIFO case is not the harness failing to reach
the read.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from helpers import bounded_outcome, set_home

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no os.mkfifo")

_ENV = {"MMS_NO_TUI": "1", "MMS_NO_HOST_PROBE": "1"}

_RUN_CLI = """
import json, os, sys
from click.testing import CliRunner
from memtomem_stm.cli.proxy import cli

os.chdir(sys.argv[1])
result = CliRunner().invoke(cli, json.loads(sys.argv[2]))
print(json.dumps({"exit": result.exit_code, "stdout": result.stdout, "stderr": result.stderr}))
"""

_RUN_HINT = """
import json, os, sys
from pathlib import Path
from memtomem_stm.cli.proxy import _pre_safe_path_registration_refresh

os.chdir(sys.argv[1])
print(json.dumps({"hint": _pre_safe_path_registration_refresh(Path(sys.argv[2]))}))
"""


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY", raising=False)
    monkeypatch.delenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", raising=False)
    return tmp_path


def _fifo(home: Path, name: str = "stm_proxy.json") -> Path:
    path = home / name
    os.mkfifo(path)
    return path


def _run(home: Path, *args: str) -> dict:
    return json.loads(bounded_outcome(_RUN_CLI, str(home), json.dumps(list(args)), env=_ENV))


def _doctor_check(outcome: dict, check_id: str) -> dict:
    document = json.loads(outcome["stdout"])
    return next(c for c in document["checks"] if c["id"] == check_id)


def test_prune_on_a_fifo_config_reports_a_read_failure(home):
    config = _fifo(home)
    outcome = _run(home, "prune", "x", "--yes", "--config", str(config))
    assert outcome["exit"] == 1, outcome
    assert f"Failed to read {config.resolve()}: OSError" in outcome["stderr"]


def test_prune_json_on_a_fifo_config_is_config_unreadable(home):
    config = _fifo(home)
    outcome = _run(home, "prune", "x", "--yes", "--json", "--config", str(config))
    assert outcome["exit"] == 1, outcome
    assert json.loads(outcome["stdout"])["error"] == "config_unreadable"


def test_tune_json_on_a_fifo_config_is_config_unreadable(home):
    config = _fifo(home)
    outcome = _run(home, "tune", "--json", "--config", str(config))
    assert outcome["exit"] == 1, outcome
    assert json.loads(outcome["stdout"])["error"] == "config_unreadable"


def test_doctor_on_a_fifo_config_fails_its_json_check(home):
    config = _fifo(home)
    outcome = _run(home, "doctor", "--json", "--config", str(config))
    assert outcome["exit"] == 1, outcome
    check = _doctor_check(outcome, "config_json")
    assert check["status"] == "FAIL"
    assert check["detail"] == "cannot read file: OSError"


def test_doctor_on_a_regular_non_object_config_reads_it(home):
    # The detail exists only when the read returned the text and it parsed.
    config = home / "stm_proxy.json"
    config.write_text("[1]", encoding="utf-8")
    outcome = _run(home, "doctor", "--json", "--config", str(config))
    assert outcome["exit"] == 1, outcome
    check = _doctor_check(outcome, "config_json")
    assert check["status"] == "FAIL"
    assert check["detail"] == "root must be a JSON object, got list"


def test_a_load_based_command_still_reads_a_regular_config(home):
    config = home / "stm_proxy.json"
    config.write_text(
        json.dumps({"upstream_servers": {"mine": {"prefix": "m", "command": "x"}}}),
        encoding="utf-8",
    )
    outcome = _run(home, "list", "--json", "--config", str(config))
    assert outcome["exit"] == 0, outcome
    assert list(json.loads(outcome["stdout"])["servers"]) == ["mine"]


def test_the_refresh_hint_on_a_fifo_mcp_json_is_none(home):
    mcp = _fifo(home, ".mcp.json")
    outcome = json.loads(bounded_outcome(_RUN_HINT, str(home), str(mcp), env=_ENV))
    assert outcome["hint"] is None


def test_the_refresh_hint_on_a_regular_mcp_json_is_unchanged(home):
    mcp = home / ".mcp.json"
    entry = {"command": "python", "args": ["-m", "memtomem_stm"]}
    mcp.write_text(json.dumps({"mcpServers": {"memtomem-stm": entry}}), encoding="utf-8")
    outcome = json.loads(bounded_outcome(_RUN_HINT, str(home), str(mcp), env=_ENV))
    assert outcome["hint"] == "mms register --client json --replace-registration"

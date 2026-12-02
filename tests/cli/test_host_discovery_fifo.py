"""A FIFO at a host config does not block the commands that only discover it (#1680).

Each case runs in a child with a timeout, so a regression fails instead of
hanging the suite.
"""

import json
import os

import pytest

from helpers import bounded_outcome, set_home
from memtomem_stm.mms import import_hosts

pytestmark = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


@pytest.mark.parametrize("prune", [False, True], ids=["no-flag", "prune-originals"])
def test_init_skips_a_cursor_fifo_and_prunes_only_what_it_imported(tmp_path, monkeypatch, prune):
    set_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MMS_NO_TUI", "1")
    monkeypatch.setenv("MMS_NO_HOST_PROBE", "1")
    cwd = tmp_path / "repo"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    fifo = tmp_path / ".cursor" / "mcp.json"
    fifo.parent.mkdir()
    os.mkfifo(fifo)
    desktop = import_hosts._desktop_config_path()
    desktop.parent.mkdir(parents=True)
    desktop.write_text(
        json.dumps({"mcpServers": {"desk": {"command": "npx"}}, "other": 1}), encoding="utf-8"
    )
    config = tmp_path / "stm_proxy.json"

    outcome = bounded_outcome(
        "import sys\n"
        "from click.testing import CliRunner\n"
        "from memtomem_stm.cli.proxy import cli\n"
        "r = CliRunner().invoke(cli, sys.argv[1:], input='all\\n\\n')\n"
        "print(r.output)\n"
        "print('exit', r.exit_code)",
        "init",
        "--no-validate",
        "--client",
        "skip",
        "--lang",
        "en",
        "--config",
        str(config),
        *(["--prune-originals"] if prune else []),
    )

    assert outcome.endswith("exit 0"), outcome
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert list(saved["upstream_servers"]) == ["desk"]
    host = json.loads(desktop.read_text(encoding="utf-8"))
    assert host["other"] == 1
    assert list(host["mcpServers"]) == ([] if prune else ["desk"])
    backup = tmp_path / ".memtomem" / "pruned_upstreams.json"
    if prune:
        [row] = json.loads(backup.read_text(encoding="utf-8"))["entries"]
        assert row["name"] == "desk"
    else:
        assert not backup.exists()
    assert fifo.is_fifo()


def test_mcp_json_writer_refuses_a_fifo(tmp_path):
    path = tmp_path / ".mcp.json"
    os.mkfifo(path)

    outcome = bounded_outcome(
        "import sys; from pathlib import Path\n"
        "from memtomem_stm.cli.proxy import _write_mcp_json_for_stm\n"
        "sys.stderr = sys.stdout\n"
        "d = Path(sys.argv[1])\n"
        "try:\n"
        "    _write_mcp_json_for_stm(d, 'memtomem-stm', [], proxy_config=d / 'stm.json')\n"
        "except SystemExit as exc:\n"
        "    print('exit', exc.code)",
        str(tmp_path),
    )

    assert "Could not read" in outcome and "not a regular file" in outcome
    assert "Registration aborted; the file was not modified." in outcome
    assert outcome.endswith("exit 1")
    assert path.is_fifo()

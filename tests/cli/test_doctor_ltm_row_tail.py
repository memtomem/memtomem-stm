"""How ``mms doctor``'s ``ltm server`` WARN ends.

One failed ping of the daemon for the settings doctor resolved does not show
that memory surfacing is off: by default a hook asks for a daemon when it
finds none, and a hook or client started with other ``MEMTOMEM_STM_*``
settings may use a daemon of its own. That one case says so. Every other cause keeps the plain
statement that LTM-dependent features are disabled.

Each status below is what the real probe returns for a scripted daemon reply,
so the wording is tied to the probe's output and not to a hand-built dict.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from memtomem_stm.cli import proxy as proxy_mod
from memtomem_stm.cli.proxy import cli
from memtomem_stm.config import STMConfig
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult
from memtomem_stm.utils.local_key import LocalKeyError

_DISABLED = (
    "only LTM-dependent features (memory surfacing) are disabled; the proxy core is unaffected"
)
_NOT_REACHED = (
    "doctor reached no daemon for the settings it resolved during this probe, which alone does "
    "not show that memory surfacing is off: by default a hook asks for a daemon to be started "
    "when it finds none, and a hook or client started with other MEMTOMEM_STM_* settings may "
    "use a different daemon, which the next-step command can show when it shares this data "
    "directory; the proxy core is unaffected"
)


def _daemon_status(
    monkeypatch: pytest.MonkeyPatch,
    reply: Any,
    *,
    command_found: bool = True,
    config: STMConfig | None = None,
) -> dict[str, Any]:
    """The real daemon-route status for a daemon that answers ``ping`` with *reply*."""

    async def ping(*_a: Any, **_k: Any) -> Any:
        if isinstance(reply, Exception):
            raise reply
        return reply

    with monkeypatch.context() as patch:
        patch.setattr("memtomem_stm.daemon.client.ping", ping)
        patch.setattr(proxy_mod.shutil, "which", lambda *_a, **_k: "/x" if command_found else None)
        return proxy_mod._ltm_daemon_status(config or STMConfig(), 1.0)


def _row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ltm: dict[str, Any]) -> dict[str, Any]:
    config = tmp_path / "stm_proxy.json"
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "fake": {"prefix": "fk", "transport": "stdio", "command": "x"}
                },
                "cache": {"tool_annotation_policy": "strict"},
            }
        ),
        encoding="utf-8",
    )

    async def fake_probe_servers(servers: Any, timeout: Any) -> dict[str, StagedProbeResult]:
        return {n: StagedProbeResult(stage=ProbeStage.TOOLS_DISCOVERED, tools=2) for n in servers}

    monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
    monkeypatch.setattr(
        proxy_mod,
        "_surfacing_bootstrap_status",
        lambda _timeout, *, measure_ltm=False, prefer_hook_daemon=False, config_path=None: {
            "enabled": True,
            "feedback_enabled": False,
            "feedback_db": None,
            "ltm_server": ltm,
        },
    )
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(config)])
    rows = [c for c in json.loads(result.output)["checks"] if c["id"] == "ltm"]
    assert len(rows) == 1, result.output
    return rows[0]


def test_a_daemon_that_did_not_answer_is_not_reported_as_surfacing_off(monkeypatch, tmp_path):
    ltm = _daemon_status(monkeypatch, None)
    # The probe's own output, so the row's condition is checked against it.
    assert (ltm["route"], ltm["daemon_reachable"]) == ("daemon", False)
    assert not ltm["ltm_command_missing"] and not ltm["discovery_key_unusable"]

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["status"] == "WARN"
    assert row["detail"] == f"{ltm['error']} — {_NOT_REACHED}"
    assert ltm["error"].startswith("shared daemon is not reachable; ")
    assert "are disabled" not in row["detail"]
    assert row["next_action"] == "mms daemon status"


def test_a_missing_ltm_command_keeps_the_plain_statement(monkeypatch, tmp_path):
    ltm = _daemon_status(monkeypatch, None, command_found=False)
    assert ltm["ltm_command_missing"] is True

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["detail"] == f"{ltm['error']} — {_DISABLED}"


# The three states a daemon reports besides "warm", and one it does not define.
@pytest.mark.parametrize("state", ["cold", "warming", "down", "not-a-state"])
def test_a_daemon_that_answers_without_a_warm_ltm_keeps_the_plain_statement(
    monkeypatch, tmp_path, state
):
    ltm = _daemon_status(monkeypatch, {"ltm": state})
    assert ltm["daemon_reachable"] is True and ltm["connected"] is False

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["detail"] == f"{ltm['error']} — {_DISABLED}"
    assert ltm["error"].startswith("shared daemon is reachable but LTM is ")


def test_an_unusable_discovery_key_keeps_the_plain_statement(monkeypatch, tmp_path):
    ltm = _daemon_status(monkeypatch, LocalKeyError("key unusable"))
    assert ltm["discovery_key_unusable"] is True and ltm["daemon_reachable"] is False

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["detail"] == f"{ltm['error']} — {_DISABLED}"


def test_surfacing_disabled_keeps_the_plain_statement(monkeypatch, tmp_path):
    config = STMConfig()
    config.surfacing.enabled = False
    ltm = _daemon_status(monkeypatch, None, config=config)
    assert ltm["skipped"] == "surfacing_disabled" and ltm["daemon_reachable"] is False

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["detail"] == f"surfacing disabled — {_DISABLED}"


def test_the_direct_route_keeps_the_plain_statement(monkeypatch, tmp_path):
    """The status ``mms health``'s direct probe builds for a command that is not on PATH."""
    with monkeypatch.context() as patch:
        patch.setattr(proxy_mod.shutil, "which", lambda *_a, **_k: None)
        ltm = proxy_mod._ltm_mcp_status(STMConfig().surfacing, 1.0)
    assert ltm["route"] == "direct" and ltm["error"]

    row = _row(monkeypatch, tmp_path, ltm)

    assert row["detail"] == f"{ltm['error']} — {_DISABLED}"

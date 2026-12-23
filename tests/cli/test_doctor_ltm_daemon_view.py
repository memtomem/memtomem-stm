"""Doctor's LTM row looks each daemon up under the config that daemon runs with (#1485).

A daemon publishes under ``config_fingerprint`` of its own build. The hook builds
from the environment alone, tolerating a proxy-only break
(``load_env_stm_config``), and never sees doctor's ``--config``; the standalone
server builds strictly from the file its own environment names. These tests
stand a fake ``ping`` in for "a daemon is live under fingerprint X" and check
which fingerprint doctor (and health) look under.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

from helpers import detached_daemon_config, set_home
from memtomem_stm.cli.proxy import _surfacing_bootstrap_status, cli
from memtomem_stm.config import STMConfig, load_env_stm_config, stm_config_for_cli
from memtomem_stm.daemon.discovery import config_fingerprint
from memtomem_stm.proxy.staged_status import ProbeStage, StagedProbeResult

CONSUMER_MODEL = "MEMTOMEM_STM_PROXY__CONSUMER_MODEL"
GHOST_OVERRIDE = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GHOST__TIMEOUT"
CONFIG_PATH = "MEMTOMEM_STM_PROXY__CONFIG_PATH"
WINDOWS_SET = f"set {CONFIG_PATH} to the file given to --config"


class LiveDaemons:
    """Fake discovery: a daemon answers only under the fingerprints it published."""

    def __init__(self, *live: str) -> None:
        self.live = set(live)
        self.pinged: list[str | None] = []
        self.requested: list[str | None] = []

    async def ping(self, config: STMConfig, *, timeout: float = 2.0, **_: Any) -> Any:
        fp = config_fingerprint(config, create_key=False)
        self.pinged.append(fp)
        return {"ltm": "warm", "pid": 1, "port": 2} if fp in self.live else None

    async def ltm_request(
        self, config: STMConfig, op: str, payload: dict[str, Any], **_: Any
    ) -> tuple[str, dict[str, Any] | None]:
        fp = config_fingerprint(config, create_key=False)
        self.requested.append(fp)
        if fp not in self.live:
            return "missing", None  # the client's state when no handshake matches
        return "ok", {"ok": True, "outcome": "ok"}


@pytest.fixture
def ghost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Scratch home and data dir, and a proxy file that declares upstream ``ghost``."""
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(tmp_path / "data"))
    # Never launch an installed LTM server on the direct route.
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", "__missing_ltm__")
    path = tmp_path / "ghost.json"
    path.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "ghost": {"prefix": "gh", "transport": "stdio", "command": "x"}
                },
                "cache": {"tool_annotation_policy": "strict"},
            }
        ),
        encoding="utf-8",
    )
    return path


def _env_b(monkeypatch: pytest.MonkeyPatch) -> None:
    """The issue's environment: a consumer model plus an override of ``ghost``.

    Only a file that declares ``ghost`` builds strictly; the hook's env-only
    build drops every proxy variable and with them the consumer model.
    """
    monkeypatch.setenv(CONSUMER_MODEL, "some-model")
    monkeypatch.setenv(GHOST_OVERRIDE, "5")


def _hook_fp() -> str:
    """The fingerprint a hook-spawned daemon publishes under (its own build)."""
    return config_fingerprint(load_env_stm_config().config, create_key=True)


def _server_fp(monkeypatch: pytest.MonkeyPatch, config_file: Path) -> str:
    """The fingerprint of a standalone server whose environment names *config_file*."""
    with monkeypatch.context() as patch:
        patch.setenv(CONFIG_PATH, str(config_file))
        return config_fingerprint(STMConfig(), create_key=True)


def _ltm_command_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """An LTM command doctor can find, so its daemon advice is not replaced by the
    advice for a missing one. The daemon route never launches it."""
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)


def _install(monkeypatch: pytest.MonkeyPatch, daemons: LiveDaemons) -> None:
    monkeypatch.setattr("memtomem_stm.daemon.client.ping", daemons.ping)
    monkeypatch.setattr("memtomem_stm.daemon.client.ltm_request", daemons.ltm_request)


def _doctor(config_path: Path | None, **kwargs: Any) -> dict[str, Any]:
    return _surfacing_bootstrap_status(
        1.0,
        prefer_hook_daemon=True,
        config_path=None if config_path is None else str(config_path),
        **kwargs,
    )


# --- the hook route --------------------------------------------------------


def test_doctor_finds_the_hook_daemon_under_the_hook_build(ghost, monkeypatch):
    _env_b(monkeypatch)
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["connected"] is True, status
    assert daemons.pinged == [hook_fp]


def _default_file_without_ghost(tmp_path: Path) -> None:
    """A valid default proxy file that does not declare ``ghost``.

    Doctor short-circuits before the LTM row when the default file is missing
    altogether, so the no-``--config`` cases need one.
    """
    default = tmp_path / "home" / ".memtomem" / "stm_proxy.json"
    default.parent.mkdir(parents=True)
    default.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "other": {"prefix": "ot", "transport": "stdio", "command": "x"}
                },
                "cache": {"tool_annotation_policy": "strict"},
            }
        ),
        encoding="utf-8",
    )


def _assert_strict_build_rejects_ghost() -> None:
    """Positive control: the strict build fails on the undeclared ``ghost`` override."""
    with pytest.raises(ValidationError) as excinfo:
        stm_config_for_cli(None)
    locs = [err["loc"] for err in excinfo.value.errors()]
    assert ("proxy", "upstream_servers", "ghost", "prefix") in locs, locs


def test_doctor_without_config_probes_despite_a_proxy_only_break(ghost, monkeypatch, tmp_path):
    _default_file_without_ghost(tmp_path)
    _env_b(monkeypatch)
    _assert_strict_build_rejects_ghost()
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(None)

    assert status.get("error") is None, status
    assert status["ltm_server"]["connected"] is True, status
    assert daemons.pinged == [hook_fp]


def test_doctor_probes_the_hook_daemon_under_an_out_of_range_proxy_field(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__MAX_DESCRIPTION_CHARS", "5")
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status.get("error") is None, status
    assert status["ltm_server"]["connected"] is True, status


def test_doctor_follows_the_nested_form_of_the_hook_opt_out(ghost, monkeypatch):
    # The hook routes on the parsed ``hook.use_daemon``, which the nested form
    # turns off (#1495), so doctor leaves the hook's daemon alone too.
    monkeypatch.setenv("MEMTOMEM_STM_HOOK", '{"use_daemon": false}')
    assert load_env_stm_config().config.hook.use_daemon is False  # positive control
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["route"] != "daemon", status
    assert daemons.pinged == []


def test_doctor_under_the_nested_opt_out_follows_the_standalone_daemon(ghost, monkeypatch):
    # The hook's route off leaves the standalone view, which still takes its
    # own daemon route when ``surfacing.use_daemon`` is on.
    monkeypatch.setenv("MEMTOMEM_STM_HOOK", '{"use_daemon": false}')
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    _env_b(monkeypatch)
    hook_fp, server_fp = _hook_fp(), _server_fp(monkeypatch, ghost)
    assert hook_fp != server_fp  # positive control: the two daemons differ
    daemons = LiveDaemons(hook_fp, server_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["route"] == "daemon", status
    assert daemons.pinged == [server_fp]


@pytest.mark.parametrize("gate", ["0", None], ids=["hook-off", "gate-unset"])
def test_doctor_reports_the_error_of_its_own_view_when_the_hook_build_fails(
    ghost, monkeypatch, gate
):
    # A non-proxy variable breaks every build, so the hook's route cannot be
    # resolved. The error doctor renders is the command's own view's, built
    # with ``--config``, which declares ``ghost``: the environment-only build
    # would also report the ``ghost`` override as incomplete.
    if gate is not None:
        monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", gate)
    monkeypatch.setenv(GHOST_OVERRIDE, "5")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__MAX_RESULTS", "nope")
    with pytest.raises(ValidationError) as ambient:
        STMConfig()
    ambient_locs = [err["loc"] for err in ambient.value.errors()]
    assert ("proxy", "upstream_servers", "ghost", "prefix") in ambient_locs  # positive control

    status = _doctor(ghost)

    error = status.get("error")
    assert error is not None, status
    assert "max_results" in error, error
    assert "ghost" not in error, error


def test_doctor_with_both_routes_on_probes_the_hook_daemon(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    _env_b(monkeypatch)
    hook_fp, server_fp = _hook_fp(), _server_fp(monkeypatch, ghost)
    assert hook_fp != server_fp  # positive control: the two daemons differ
    daemons = LiveDaemons(hook_fp, server_fp)
    _install(monkeypatch, daemons)

    _doctor(ghost)

    assert daemons.pinged == [hook_fp]


def test_doctor_measures_the_hook_daemon(ghost, monkeypatch):
    _env_b(monkeypatch)
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost, measure_ltm=True)

    measurement = status["ltm_server"]["measurement"]
    assert measurement is not None, status
    assert measurement["completed_samples"] == measurement["requested_samples"] == 5
    assert daemons.requested == [hook_fp] * 5
    assert daemons.pinged == [hook_fp, hook_fp]  # the initial ping and the refresh


def _doctor_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *args: str) -> dict[str, Any]:
    """``mms doctor --json`` with upstream probes stubbed; the checks by id."""
    from memtomem_stm.cli import proxy as proxy_mod

    async def fake_probe_servers(servers, timeout):
        return {n: StagedProbeResult(stage=ProbeStage.TOOLS_DISCOVERED, tools=2) for n in servers}

    monkeypatch.setattr(proxy_mod, "_probe_servers", fake_probe_servers)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    result = CliRunner().invoke(cli, ["doctor", "--json", *args])
    return {c["id"]: c for c in json.loads(result.output)["checks"]}


def test_doctor_cli_ltm_row_passes_for_a_live_hook_daemon(ghost, monkeypatch, tmp_path):
    _env_b(monkeypatch)
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))

    assert checks["ltm"]["status"] == "PASS", checks["ltm"]
    assert daemons.pinged == [hook_fp]


def test_doctor_cli_without_config_reports_the_break_and_the_live_daemon(
    ghost, monkeypatch, tmp_path
):
    _default_file_without_ghost(tmp_path)
    _env_b(monkeypatch)
    _assert_strict_build_rejects_ghost()
    hook_fp = _hook_fp()
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    checks = _doctor_cli(monkeypatch, tmp_path)

    # The proxy checks still report the break; the LTM row reports the daemon.
    assert checks["config_schema"]["status"] == "FAIL", checks["config_schema"]
    assert checks["env_overrides"]["status"] == "WARN", checks["env_overrides"]
    assert checks["ltm"]["status"] == "PASS", checks["ltm"]
    assert daemons.pinged == [hook_fp]


# --- routes and views that must not move ------------------------------------


def test_doctor_standalone_route_keeps_the_config_flag_view(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", "0")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    _env_b(monkeypatch)
    server_fp = _server_fp(monkeypatch, ghost)
    assert server_fp != _hook_fp()  # positive control: the env view would miss it
    daemons = LiveDaemons(server_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["connected"] is True, status
    assert daemons.pinged == [server_fp]


def test_health_with_both_routes_on_probes_the_standalone_daemon(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    _env_b(monkeypatch)
    hook_fp, server_fp = _hook_fp(), _server_fp(monkeypatch, ghost)
    daemons = LiveDaemons(hook_fp, server_fp)
    _install(monkeypatch, daemons)

    _surfacing_bootstrap_status(1.0, config_path=str(ghost))

    assert daemons.pinged == [server_fp]


def test_doctor_hook_route_with_surfacing_disabled_pings_nothing(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")
    daemons = LiveDaemons(_hook_fp())
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["skipped"] == "surfacing_disabled", status
    assert daemons.pinged == []


def test_without_a_break_the_hook_view_and_the_flag_view_agree(ghost, monkeypatch):
    monkeypatch.setenv(CONSUMER_MODEL, "some-model")
    hook_fp = _hook_fp()
    assert hook_fp == config_fingerprint(stm_config_for_cli(ghost), create_key=False)
    daemons = LiveDaemons(hook_fp)
    _install(monkeypatch, daemons)

    status = _doctor(ghost)

    assert status["ltm_server"]["connected"] is True, status


@pytest.mark.parametrize(
    ("env", "expected", "next_action"),
    [
        (
            {"MEMTOMEM_STM_HOOK__USE_DAEMON": "0"},
            "needs a daemon route",
            "set surfacing.use_daemon to true in MEMTOMEM_STM_SURFACING__USE_DAEMON",
        ),
        # The nested opt-out leaves the flat variable unset, so the advice
        # must name the payload too (#1495), beside the flat name (#1565).
        (
            {"MEMTOMEM_STM_HOOK": '{"use_daemon": false}'},
            "needs a daemon route",
            "set hook.use_daemon to true in MEMTOMEM_STM_HOOK__USE_DAEMON and every "
            "spelling of the use_daemon key in MEMTOMEM_STM_HOOK",
        ),
        ({}, "requires a running daemon", "mms daemon start"),
    ],
    ids=["flat-opt-out", "nested-opt-out", "hook-route"],
)
def test_doctor_measurement_warning_names_the_missing_piece(
    ghost, monkeypatch, tmp_path, env, expected, next_action
):
    # Direct route (hook daemon off, no standalone daemon), or the hook's route
    # with no daemon running under its fingerprint.
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    _install(monkeypatch, LiveDaemons())

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")

    measurement = checks["ltm_measurement"]
    assert measurement["status"] == "WARN", measurement
    assert expected in measurement["detail"], measurement
    assert next_action in measurement["next_action"], measurement


@pytest.mark.parametrize("hook_daemon", [None, "0"], ids=["hook-route", "direct-route"])
def test_doctor_measurement_warning_when_surfacing_is_disabled(
    ghost, monkeypatch, tmp_path, hook_daemon
):
    # Either probe skips before any ping, so the row must not claim the daemon
    # is down, nor ask for a daemon route.
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")
    if hook_daemon is not None:
        monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", hook_daemon)
    daemons = LiveDaemons(_hook_fp())
    _install(monkeypatch, daemons)

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")

    measurement = checks["ltm_measurement"]
    assert measurement["status"] == "WARN", measurement
    assert "surfacing is disabled" in measurement["detail"], measurement
    assert "mms daemon start" not in (measurement["next_action"] or ""), measurement
    assert daemons.pinged == []


def test_doctor_measurement_warning_when_the_bootstrap_fails(ghost, monkeypatch, tmp_path):
    # A non-proxy break fails the hook's build too, so no route was chosen.
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__MAX_RESULTS", "nope")
    daemons = LiveDaemons()
    _install(monkeypatch, daemons)

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")

    assert "invalid configuration" in checks["ltm"]["detail"], checks["ltm"]
    measurement = checks["ltm_measurement"]
    assert measurement["status"] == "WARN", measurement
    assert "result unavailable" in measurement["detail"], measurement
    assert "daemon route" not in measurement["detail"], measurement
    assert daemons.pinged == []


# --- advice that names the --config file (#1504) ------------------------------


def _standalone_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", "0")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")


def _named(path: Path) -> str:
    """The POSIX ``env`` prefix naming *path*, or the Windows prose."""
    if sys.platform == "win32":
        return f"{WINDOWS_SET}, then run "
    return f"env {CONFIG_PATH}={shlex.quote(str(path.resolve()))} "


@pytest.mark.skipif(sys.platform == "win32", reason="the advised form is POSIX shell syntax")
def test_the_advised_standalone_start_builds_the_daemon_doctor_looked_for(
    ghost, monkeypatch, tmp_path
):
    config = tmp_path / "it's a dir" / "ghost.json"
    config.parent.mkdir()
    config.write_bytes(ghost.read_bytes())
    _standalone_route(monkeypatch)
    _env_b(monkeypatch)
    # The shell already names another file; the explicit one must win.
    other = tmp_path / "other.json"
    other.write_text('{"upstream_servers": {}}', encoding="utf-8")
    monkeypatch.setenv(CONFIG_PATH, str(other))
    # Creates the discovery key too: doctor's ping never does.
    server_fp = _server_fp(monkeypatch, config)
    assert config_fingerprint(load_env_stm_config().config, create_key=False) != server_fp
    daemons = LiveDaemons()
    _install(monkeypatch, daemons)

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(config), "--measure-ltm")

    assert daemons.pinged == [server_fp]
    stub = tmp_path / "bin" / "mms"
    stub.parent.mkdir()
    stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "${CONFIG_PATH}" "$@"\n', encoding="utf-8")
    stub.chmod(0o755)
    shell = subprocess.run(
        ["sh", "-c", checks["ltm_measurement"]["next_action"]],
        env={**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    value, *argv = shell.stdout.splitlines()
    assert value == str(config.resolve())

    children: list[str | None] = []

    def spawn_child() -> None:
        fp = config_fingerprint(detached_daemon_config(), create_key=False)
        children.append(fp)
        daemons.live.add(str(fp))

    monkeypatch.setattr("memtomem_stm.daemon.spawn._spawn_detached", spawn_child)
    monkeypatch.setenv(CONFIG_PATH, value)

    result = CliRunner().invoke(cli, argv)

    assert result.exit_code == 0, result.output
    assert children == [server_fp]


def test_standalone_advice_names_the_config_file(ghost, monkeypatch, tmp_path):
    _ltm_command_found(monkeypatch)
    _standalone_route(monkeypatch)
    _install(monkeypatch, LiveDaemons())

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")

    start, status = (f"{_named(ghost)}mms daemon {sub}" for sub in ("start", "status"))
    assert checks["ltm_measurement"]["next_action"] == start
    assert checks["ltm"]["next_action"] == status
    run = (
        f"{WINDOWS_SET}, then run `mms daemon status`"
        if sys.platform == "win32"
        else f"run `{status}`"
    )
    assert checks["ltm"]["detail"].startswith(f"shared daemon is not reachable; {run}")


@pytest.mark.parametrize(
    ("replied", "subcommand"),
    [({"timeout_samples": 0}, "status"), (None, "restart")],
    ids=["failed-requests", "predates-counters"],
)
def test_standalone_outcome_advice_names_the_config_file(
    ghost, monkeypatch, tmp_path, replied, subcommand
):
    surface: dict[str, Any] = {"samples": 5}
    if replied is not None:
        surface.update(timeout_samples=2, error_samples=0, pre_rpc_faults=0)

    async def ping(config: STMConfig, *, timeout: float = 2.0, **_: Any) -> Any:
        return {"ltm": "warm", "pid": 1, "port": 2, "latency": {"surface": surface}}

    _standalone_route(monkeypatch)
    monkeypatch.setattr("memtomem_stm.daemon.client.ping", ping)

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))

    assert checks["surfacing_outcomes"]["next_action"] == f"{_named(ghost)}mms daemon {subcommand}"


def test_standalone_advice_stays_bare_without_an_explicit_config(ghost, monkeypatch, tmp_path):
    _ltm_command_found(monkeypatch)
    # The environment names the file, so a bare command builds from it too.
    _standalone_route(monkeypatch)
    monkeypatch.setenv(CONFIG_PATH, str(ghost))
    _install(monkeypatch, LiveDaemons())

    checks = _doctor_cli(monkeypatch, tmp_path, "--measure-ltm")

    assert checks["ltm_measurement"]["next_action"] == "mms daemon start"
    assert checks["ltm"]["next_action"] == "mms daemon status"


def test_direct_route_advice_asks_for_a_rerun_with_the_config(ghost, monkeypatch, tmp_path):
    from memtomem_stm.cli.proxy import _shell_join

    monkeypatch.setenv("MEMTOMEM_STM_HOOK__USE_DAEMON", "0")
    _install(monkeypatch, LiveDaemons())

    explicit = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")
    monkeypatch.setenv(CONFIG_PATH, str(ghost))
    second = tmp_path / "second"
    second.mkdir()
    implicit = _doctor_cli(monkeypatch, second, "--measure-ltm")

    setting = (
        "set hook.use_daemon to true in MEMTOMEM_STM_HOOK__USE_DAEMON or "
        "set surfacing.use_daemon to true in MEMTOMEM_STM_SURFACING__USE_DAEMON; "
    )
    action = explicit["ltm_measurement"]["next_action"]
    argv = ["mms", "doctor", "--measure-ltm", "--config", str(ghost.resolve())]
    rerun = (
        "then rerun mms doctor --measure-ltm with the same --config"
        if sys.platform == "win32"
        else f"then rerun `{_shell_join(argv)}`"
    )
    assert action == setting + rerun
    assert "mms daemon" not in action
    # Without --config too: no single start command serves both routes (#1565).
    assert implicit["ltm_measurement"]["next_action"] == (
        setting + "then rerun `mms doctor --measure-ltm`"
    )


async def _no_probes(servers: Any, timeout: float) -> dict[str, Any]:
    return {}


def test_the_json_report_does_not_carry_the_private_config_key(ghost, monkeypatch, tmp_path):
    _standalone_route(monkeypatch)
    _install(monkeypatch, LiveDaemons())
    monkeypatch.setattr("memtomem_stm.cli.proxy._probe_servers", _no_probes)

    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(ghost)])

    surfacing = json.loads(result.output)["surfacing"]
    assert not [key for key in surfacing if key.startswith("_")], surfacing


@pytest.mark.parametrize("explicit", [True, False], ids=["flag", "environment"])
def test_health_error_names_the_config_only_when_the_flag_did(ghost, monkeypatch, explicit):
    _ltm_command_found(monkeypatch)
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    monkeypatch.setenv(CONFIG_PATH, str(ghost))
    _install(monkeypatch, LiveDaemons())
    monkeypatch.setattr("memtomem_stm.cli.proxy._probe_servers", _no_probes)
    args = ["health", "--json"] + (["--config", str(ghost)] if explicit else [])

    result = CliRunner().invoke(cli, args)

    error = json.loads(result.output)["surfacing"]["ltm_server"]["error"]
    assert (CONFIG_PATH in error) is explicit, error
    assert (str(ghost.resolve()) in error) is (explicit and sys.platform != "win32"), error


def test_windows_advice_never_prints_the_config_path(monkeypatch, tmp_path):
    # No quoting is right for both cmd.exe and PowerShell, so no path is shown.
    from memtomem_stm.cli.proxy import _daemon_command, _measure_rerun, _run_daemon_command

    monkeypatch.setattr(sys, "platform", "win32")
    config = tmp_path / "R&D $HOME %TEMP%" / "stm proxy.json"

    command = _daemon_command("start", hook_command=False, config_file=config)
    phrase = _run_daemon_command("status", hook_command=False, config_file=config)
    rerun = _measure_rerun(config)

    assert command == f"{WINDOWS_SET}, then run mms daemon start"
    assert phrase == f"{WINDOWS_SET}, then run `mms daemon status`"
    assert rerun == "then rerun mms doctor --measure-ltm with the same --config"


def test_an_unrenderable_config_path_is_never_wrapped_as_a_command(monkeypatch):
    # The path is withheld, but the advice still says how to name the file (#1566).
    from memtomem_stm.cli.proxy import _daemon_command, _measure_rerun, _run_daemon_command

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "environ", {})
    config = Path("bad\nname.json")
    by_hand = f"run mms daemon {{}} with env, setting {CONFIG_PATH} to the file given to --config"

    command = _daemon_command("start", hook_command=False, config_file=config)
    phrase = _run_daemon_command("status", hook_command=False, config_file=config)

    assert command == "# " + by_hand.format("start")
    assert phrase == by_hand.format("status")
    assert _measure_rerun(config) == "then rerun mms doctor --measure-ltm with the same --config"


# --- a differently-cased spelling of the variable (#1566) ---------------------

SHADOW = "memtomem_stm_proxy__config_path"


def test_config_path_spellings_fold_case_as_settings_does():
    from memtomem_stm.cli.proxy import _config_path_spellings

    environ = {
        CONFIG_PATH: "a",
        SHADOW: "b",
        "Memtomem_Stm_Proxy__Config_Path": "c",
        f"{CONFIG_PATH}X": "d",
        "MEMTOMEM_STM_PROXY__CONFIG": "e",
    }

    assert _config_path_spellings(environ) == [
        "Memtomem_Stm_Proxy__Config_Path",
        SHADOW,
        CONFIG_PATH,
    ]
    assert _config_path_spellings({}) == [CONFIG_PATH]
    assert _config_path_spellings({CONFIG_PATH: "a"}) == [CONFIG_PATH]


def test_a_shadowing_spelling_is_given_the_same_file(monkeypatch, tmp_path):
    from memtomem_stm.cli.proxy import _daemon_command, _run_daemon_command

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "environ", {SHADOW: "/elsewhere.json", CONFIG_PATH: "/x.json"})
    config = tmp_path / "it's" / "ghost.json"
    value = shlex.quote(str(config))

    command = _daemon_command("start", hook_command=False, config_file=config)
    phrase = _run_daemon_command("status", hook_command=False, config_file=config)

    assert command == f"env {SHADOW}={value} {CONFIG_PATH}={value} mms daemon start"
    assert phrase == f"run `env {SHADOW}={value} {CONFIG_PATH}={value} mms daemon status`"


def test_an_unrenderable_path_names_every_spelling_to_set(monkeypatch):
    from memtomem_stm.cli.proxy import _daemon_command, _run_daemon_command

    monkeypatch.setattr(sys, "platform", "linux")
    second = "Memtomem_Stm_Proxy__Config_Path"
    monkeypatch.setattr(os, "environ", {SHADOW: "/elsewhere.json", second: "/elsewhere.json"})

    command = _daemon_command("start", hook_command=False, config_file=Path("bad\nname.json"))

    assert command == (
        f"# run mms daemon start with env, setting {second}, {SHADOW} and {CONFIG_PATH} "
        "to the file given to --config"
    )
    # Pasted into zsh with INTERACTIVE_COMMENTS off, the line is parsed: no
    # character may substitute, redirect, glob, group or chain (#1566 review).
    assert re.fullmatch(r"# [A-Za-z0-9_ ,-]+", command), command
    phrase = _run_daemon_command("status", hook_command=False, config_file=Path("bad\nname.json"))
    assert phrase == command.removeprefix("# ").replace("start", "status")


def test_windows_advice_ignores_the_environment(monkeypatch, tmp_path):
    # Windows names are case-insensitive: there is only one variable to set.
    from memtomem_stm.cli.proxy import _daemon_command

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "environ", {SHADOW: "/elsewhere.json"})

    command = _daemon_command("start", hook_command=False, config_file=tmp_path / "a.json")

    assert command == f"{WINDOWS_SET}, then run mms daemon start"


@pytest.mark.skipif(sys.platform == "win32", reason="case-distinct names need a POSIX host")
def test_doctor_advice_names_a_shadowing_spelling(ghost, monkeypatch, tmp_path):
    _standalone_route(monkeypatch)
    _install(monkeypatch, LiveDaemons())
    other = tmp_path / "other.json"
    monkeypatch.setenv(SHADOW, str(other))

    checks = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost), "--measure-ltm")

    value = shlex.quote(str(ghost.resolve()))
    assert checks["ltm_measurement"]["next_action"] == (
        f"env {SHADOW}={value} {CONFIG_PATH}={value} mms daemon start"
    )


_PROBE = (
    "import os, sys\n"
    "from memtomem_stm.config import load_env_stm_config\n"
    "names = sorted(n for n in os.environ if n.lower() == sys.argv[1].lower())\n"
    "print(load_env_stm_config().config.proxy.config_path)\n"
    "for name in names:\n"
    "    print(name, os.environ[name])\n"
)


@pytest.mark.skipif(sys.platform == "win32", reason="the advised form is POSIX shell syntax")
@pytest.mark.parametrize("prelude", ["", f"readonly {SHADOW}; "], ids=["exported", "readonly"])
def test_the_advised_command_reaches_the_child_under_every_spelling(
    ghost, monkeypatch, tmp_path, prelude
):
    # The shell's own environment order decides between case-equivalent names,
    # so every spelling must carry the file; ``env`` also passes a readonly one.
    other = tmp_path / "other.json"
    second = "Memtomem_Stm_Proxy__Config_Path"
    shadows = {SHADOW: str(other), second: str(other)}
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "environ", {**os.environ, **shadows})
    from memtomem_stm.cli.proxy import _daemon_command

    command = _daemon_command("start", hook_command=False, config_file=ghost)
    stub = tmp_path / "bin" / "mms"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\nexec "$STM_PY" -c "$STM_PROBE" "$STM_NAME"\n', encoding="utf-8")
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
        "STM_PY": sys.executable,
        "STM_PROBE": _PROBE,
        "STM_NAME": CONFIG_PATH,
    }

    shell = subprocess.run(
        ["/bin/sh", "-c", prelude + command], env=env, capture_output=True, text=True, check=True
    )

    resolved, *spellings = shell.stdout.splitlines()
    assert resolved == str(ghost)
    assert spellings == [f"{name} {ghost}" for name in sorted([CONFIG_PATH, SHADOW, second])]


def test_a_late_bootstrap_failure_does_not_leak_the_private_config_key(ghost, monkeypatch):
    # The key is recorded before this read, so the failed report carries it too.
    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("summary unreadable")

    _standalone_route(monkeypatch)
    _install(monkeypatch, LiveDaemons())
    monkeypatch.setattr("memtomem_stm.surfacing.feedback_store.read_surfacing_summary", broken)
    monkeypatch.setattr("memtomem_stm.cli.proxy._probe_servers", _no_probes)
    assert "_standalone_config" in _doctor(ghost)  # the case under test is reached

    result = CliRunner().invoke(cli, ["doctor", "--json", "--config", str(ghost)])

    surfacing = json.loads(result.output)["surfacing"]
    assert surfacing["error"], surfacing
    assert not [key for key in surfacing if key.startswith("_")], surfacing


def test_health_key_error_stays_bare_when_only_the_environment_names_the_config(
    ghost, monkeypatch, tmp_path
):
    from memtomem_stm.daemon import discovery

    data_dir = tmp_path / "cnryDataDir"
    data_dir.mkdir()
    discovery.discovery_key_path(data_dir).write_bytes(b"not a key\n")
    monkeypatch.setenv("MEMTOMEM_STM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    monkeypatch.setenv(CONFIG_PATH, str(ghost))
    monkeypatch.setattr("memtomem_stm.cli.proxy._probe_servers", _no_probes)

    result = CliRunner().invoke(cli, ["health", "--json"])

    block = json.loads(result.output)["surfacing"]["ltm_server"]
    assert block["discovery_key_unusable"] is True, block
    assert block["error"].endswith("(LocalKeyError); run `mms daemon status`"), block
    assert "cnryDataDir" not in result.output


# --- the LTM command is not installed -------------------------------------------


@pytest.mark.parametrize(
    ("command", "advice"),
    [
        ("memtomem-server", "install memtomem (`uv tool install memtomem`)"),
        ("__missing_ltm__", "correct MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND"),
    ],
    ids=["default", "custom"],
)
def test_unreachable_daemon_row_names_a_missing_ltm_command(
    ghost, monkeypatch, tmp_path, command, advice
):
    """A fresh install without memtomem: `mms daemon status` only says "stopped",
    so the row names the cause and what to install or correct."""
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", command)
    monkeypatch.setattr("memtomem_stm.cli.proxy.shutil.which", lambda *_a, **_k: None)
    _install(monkeypatch, LiveDaemons())

    row = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))["ltm"]

    assert row["status"] == "WARN"
    assert row["detail"].startswith(f"{command} not on PATH; shared daemon is not reachable — ")
    assert row["next_action"].startswith(advice), row


@pytest.mark.parametrize(("state", "hinted"), [("cold", True), ("warming", False), ("down", False)])
def test_a_running_daemon_keeps_its_diagnosis(ghost, monkeypatch, tmp_path, state, hinted):
    # It may have been started with a PATH that has the command.
    async def ping(config: STMConfig, **_: Any) -> Any:
        return {"ltm": state, "pid": 1, "port": 2}

    monkeypatch.setattr("memtomem_stm.daemon.client.ping", ping)
    monkeypatch.setattr("memtomem_stm.cli.proxy.shutil.which", lambda *_a, **_k: None)

    row = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))["ltm"]

    hint = " (__missing_ltm__ not on PATH here)" if hinted else ""
    assert row["detail"].startswith(f"shared daemon is reachable but LTM is {state}{hint} — ")
    assert row["next_action"] == "mms daemon status"


def test_health_escapes_the_missing_command(ghost, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "1")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", "gone\n  forged: PASS")
    monkeypatch.setattr("memtomem_stm.cli.proxy.shutil.which", lambda *_a, **_k: None)
    monkeypatch.setattr("memtomem_stm.cli.proxy._probe_servers", _no_probes)
    _install(monkeypatch, LiveDaemons())

    text = CliRunner().invoke(cli, ["health", "--config", str(ghost), "--timeout", "1"]).output

    assert "gone\\u000A  forged: PASS not on PATH; shared daemon is not reachable" in text


def test_warm_daemon_outranks_a_command_missing_here(ghost, monkeypatch, tmp_path):
    # The daemon may have been started with another PATH; a warm one has an LTM.
    monkeypatch.setattr("memtomem_stm.cli.proxy.shutil.which", lambda *_a, **_k: None)
    _install(monkeypatch, LiveDaemons(_hook_fp()))

    row = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))["ltm"]

    assert row["status"] == "PASS"
    assert "not on PATH" not in row["detail"]


@pytest.mark.parametrize("missing", ["installed", "network"])
def test_daemon_row_keeps_its_advice_when_no_command_is_missing(
    ghost, monkeypatch, tmp_path, missing
):
    if missing == "installed":
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_COMMAND", sys.executable)
    else:  # the command is not used on a network transport
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_TRANSPORT", "sse")
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__LTM_MCP_URL", "http://127.0.0.1:9/sse")
    _install(monkeypatch, LiveDaemons())

    row = _doctor_cli(monkeypatch, tmp_path, "--config", str(ghost))["ltm"]

    assert row["detail"].startswith("shared daemon is not reachable; run `mms daemon status`")
    assert row["next_action"] == "mms daemon status"


@pytest.mark.parametrize("found", [True, False])
@pytest.mark.parametrize("reply", [None, {"ltm": "cold"}], ids=["no-daemon", "cold"])
def test_ltm_command_missing_marks_only_an_unreachable_daemon(monkeypatch, found, reply):
    from memtomem_stm.cli import proxy as proxy_mod

    async def ping(*_a: Any, **_k: Any) -> Any:
        return reply

    monkeypatch.setattr("memtomem_stm.daemon.client.ping", ping)
    monkeypatch.setattr(proxy_mod.shutil, "which", lambda *_a, **_k: "/x" if found else None)

    status = proxy_mod._ltm_daemon_status(STMConfig(), 1.0)

    assert status["ltm_command_missing"] is (reply is None and not found)

"""A ``MEMTOMEM_STM_*`` value nested too deeply to accept (#1590).

It used to raise ``RecursionError`` out of every settings read, so ``mms``
commands ended in a traceback and, under ``--json``, an empty stdout. It is now
a ``SettingsError`` like any other value that cannot be decoded, whether it is
deeper than ``MAX_ENV_JSON_DEPTH`` or too deep for the decoder itself.

Three ways in. The overlay tests pass real 100,000-deep payloads through
``collect_proxy_env_overrides(environ=...)``, which sets no process variable.
Most tests that read the process environment inject the decoder's
``RecursionError`` for a short marker instead: a 100,000-deep payload is
200,000 characters, past the Windows environment-variable limit. The
fixed-limit tests use real payloads one level past ``MAX_ENV_JSON_DEPTH``,
short enough for a process variable.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError
from pydantic_settings import PydanticBaseSettingsSource, SettingsError

from memtomem_stm.cli._defaults import resolve_cli_config_path
from memtomem_stm.proxy import config as config_module
from memtomem_stm.cli.proxy import cli
from memtomem_stm.config import STMConfig, load_env_stm_config
from memtomem_stm.proxy.config import (
    MAX_ENV_JSON_DEPTH,
    ProxyConfig,
    _rejected_env_error,
    collect_proxy_env_overrides,
    env_error_is_too_deep,
    env_var_hint_for_validation_error,
)

DEEP = "[" * 100_000 + "]" * 100_000
MARKER = "deep-1590-marker"

BARE = "MEMTOMEM_STM_PROXY"
LEAF = "MEMTOMEM_STM_PROXY__TOOLGRAPH__ARGS"
SERVER = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__SV"


@pytest.fixture
def decoder_too_deep(monkeypatch):
    """Make the settings decoder raise ``RecursionError`` for ``MARKER``.

    Patched on the class, before any source is built, so the guard wraps this
    decoder the way it wraps the real one.
    """
    real = PydanticBaseSettingsSource.decode_complex_value

    def decode(self, field_name, field, value):
        if isinstance(value, str) and MARKER in value:
            raise RecursionError("injected decoder recursion limit")
        return real(self, field_name, field, value)

    monkeypatch.setattr(PydanticBaseSettingsSource, "decode_complex_value", decode)


# ---------------------------------------------------------------- the overlay


@pytest.mark.parametrize(
    ("env", "name"),
    [
        ({BARE: '{"toolgraph": {"env": ' + DEEP + "}}"}, BARE),
        (
            {"MEMTOMEM_STM_PROXY__TOOLGRAPH": '{"env": ' + DEEP + "}"},
            "MEMTOMEM_STM_PROXY__TOOLGRAPH",
        ),
        ({LEAF: DEEP}, LEAF),
        # pydantic-settings keeps an upstream server entry raw when it fails to
        # decode as a ValueError; the guard must not be swallowed there.
        ({SERVER: DEEP}, SERVER),
        ({SERVER: DEEP, SERVER + "__PREFIX": "sv"}, SERVER),
    ],
    ids=["bare", "block", "leaf", "server-entry", "server-entry-with-child"],
)
def test_overlay_names_a_value_too_deep_to_decode(env, name):
    overlay = collect_proxy_env_overrides(env)

    assert overlay.too_deep == frozenset({name.lower()})
    assert name.lower() in overlay.malformed


def test_overlay_rejects_a_bare_block_too_deep_and_says_why(caplog):
    with caplog.at_level("WARNING"):
        overlay = collect_proxy_env_overrides({BARE: '{"toolgraph": {"env": ' + DEEP + "}}"})

    assert overlay.rejected == frozenset({BARE})
    assert _rejected_env_error(overlay) == (
        "MEMTOMEM_STM_PROXY is nested too deeply to parse and was ignored entirely"
    )
    assert "(nested too deeply to parse)" in caplog.text
    assert "[[[[" not in caplog.text


def test_overlay_keeps_its_old_wording_for_a_bare_block_that_is_not_json():
    overlay = collect_proxy_env_overrides({BARE: "{bad"})

    assert overlay.too_deep == frozenset()
    assert _rejected_env_error(overlay) == (
        "MEMTOMEM_STM_PROXY could not be decoded as a proxy config object and was ignored entirely"
    )


def test_overlay_does_not_call_an_ordinary_malformed_sibling_too_deep():
    # The per-variable probes run while the combined depth error is handled,
    # so each probe's own error has it as ``__context__``.
    overlay = collect_proxy_env_overrides({LEAF: DEEP, "MEMTOMEM_STM_PROXY__CACHE": "{bad"})

    assert overlay.malformed == frozenset({LEAF.lower(), "memtomem_stm_proxy__cache"})
    assert overlay.too_deep == frozenset({LEAF.lower()})


def test_overlay_keeps_a_config_path_set_beside_a_value_too_deep(tmp_path):
    other = tmp_path / "other.json"
    env = {LEAF: DEEP, "MEMTOMEM_STM_PROXY__CONFIG_PATH": str(other)}

    assert collect_proxy_env_overrides(env).fragment["config_path"] == str(other)


def _nest(depth: int, kind: str = "list") -> str:
    if kind == "dict":
        return '{"k": ' * depth + "1" + "}" * depth
    return "[" * depth + "]" * depth


@pytest.mark.parametrize("kind", ["list", "dict"])
@pytest.mark.parametrize("name", [LEAF, SERVER])
def test_overlay_refuses_one_level_past_the_fixed_limit(name, kind):
    at_limit = collect_proxy_env_overrides({name: _nest(MAX_ENV_JSON_DEPTH, kind)})
    assert at_limit.too_deep == frozenset()

    overlay = collect_proxy_env_overrides({name: _nest(MAX_ENV_JSON_DEPTH + 1, kind)})

    assert overlay.too_deep == frozenset({name.lower()})


def test_stm_config_refuses_a_real_value_past_the_fixed_limit(monkeypatch):
    # Short enough for a real process variable on every platform.
    monkeypatch.setenv(LEAF, _nest(MAX_ENV_JSON_DEPTH + 1))

    with pytest.raises(SettingsError) as info:
        STMConfig()

    assert env_error_is_too_deep(info.value)


def test_two_overlapping_values_past_the_limit_are_refused_before_any_merge():
    # The pair #1595 reports: each decodes, and merging them used to recurse
    # past the interpreter's limit. Each is now refused on its own.
    deep = '{"a": ' * 3000 + "1" + "}" * 3000
    tool = "MEMTOMEM_STM_PROXY__TOOLGRAPH"
    env = {BARE: '{"toolgraph": {"env": ' + deep + "}}", tool: '{"env": ' + deep + "}"}

    overlay = collect_proxy_env_overrides(env)

    assert overlay.too_deep == frozenset({BARE.lower(), tool.lower()})


@pytest.mark.skipif(
    sys.version_info < (3, 14), reason="the decoder's limit is the C stack from 3.14"
)
def test_a_value_is_too_deep_even_where_the_decoder_has_stack_to_spare():
    # On 3.14 the decoder's limit is the C stack, so with enough of it DEEP
    # decodes, and failed later instead (#1590, Linux CI). The outcome must
    # not depend on the stack.
    outcome: dict[str, object] = {}

    def probe() -> None:
        try:
            json.loads(DEEP)
            outcome["decoded"] = True
        except RecursionError:
            outcome["decoded"] = False
        outcome["too_deep"] = collect_proxy_env_overrides({LEAF: DEEP}).too_deep

    try:
        previous = threading.stack_size(256 * 1024 * 1024)
    except (ValueError, RuntimeError, OverflowError) as exc:
        pytest.skip(f"cannot size a thread stack here: {exc}")
    try:
        thread = threading.Thread(target=probe)
        thread.start()
    except RuntimeError as exc:
        pytest.skip(f"cannot start a thread with that stack here: {exc}")
    finally:
        threading.stack_size(previous)
    thread.join()

    assert "too_deep" in outcome, "the probe raised; see the thread exception above"
    assert outcome["too_deep"] == frozenset({LEAF.lower()})
    if not outcome["decoded"]:
        pytest.skip("the decoder still runs out of stack here, so the cap went untested")


# ------------------------------------------------------------ settings builds


@pytest.mark.parametrize(
    "env",
    [
        {LEAF: MARKER},
        {SERVER: MARKER, SERVER + "__PREFIX": "sv"},
        {"MEMTOMEM_STM_SURFACING": MARKER},
    ],
    ids=["proxy-leaf", "proxy-server-entry", "outside-proxy"],
)
def test_stm_config_raises_a_settings_error_for_a_value_too_deep(
    decoder_too_deep, monkeypatch, env
):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(SettingsError) as info:
        STMConfig()

    assert env_error_is_too_deep(info.value)


def test_a_settings_error_for_another_reason_is_not_too_deep(decoder_too_deep, monkeypatch):
    # The bare block is decoded first and fails as plain bad JSON.
    monkeypatch.setenv(BARE, "{bad")
    monkeypatch.setenv(LEAF, MARKER)

    with pytest.raises(SettingsError) as info:
        STMConfig()

    assert not env_error_is_too_deep(info.value)


def test_hook_and_daemon_build_ignores_every_proxy_value_and_keeps_its_flags(
    decoder_too_deep, monkeypatch
):
    monkeypatch.setenv(LEAF, MARKER)
    # A valid proxy variable beside it is dropped with it: the retry removes
    # every proxy variable, not only the one that failed.
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")

    loaded = load_env_stm_config({"MEMTOMEM_STM_HOOK__USE_DAEMON": "false"})

    assert isinstance(loaded.proxy_error, SettingsError)
    assert env_error_is_too_deep(loaded.proxy_error)
    assert ProxyConfig.model_fields["enabled"].default is False
    assert loaded.config.proxy.enabled is False
    assert loaded.config.surfacing.enabled is False
    assert loaded.config.hook.use_daemon is False


def test_validation_hint_reads_past_a_value_too_deep_that_a_null_block_hid():
    # ``MEMTOMEM_STM_PROXY=null`` hides its descendants from the build, so the
    # deep value is never decoded there and validation fails on an init value;
    # the hint then reads each variable's JSON itself. ``environ`` keeps the
    # real payload out of the process environment.
    with pytest.raises(ValidationError) as info:
        STMConfig(proxy={"upstream_servers": {"sv": {"command": "echo"}}})  # type: ignore[arg-type]
    environ = {BARE: "null", "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS": DEEP}

    hint = env_var_hint_for_validation_error(info.value, environ)

    assert hint == ""


def test_validation_hint_does_not_blame_an_object_past_the_fixed_limit():
    # The variable declares the failing entry, but settings refuses it as too
    # deep, so it is not what the build read. One level shallower, it is.
    with pytest.raises(ValidationError) as info:
        STMConfig(proxy={"upstream_servers": {"sv": {"command": "echo"}}})  # type: ignore[arg-type]
    servers = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS"

    def hint_for(pad_depth: int) -> str:
        value = '{"sv": {"command": "echo"}, "pad": ' + _nest(pad_depth) + "}"
        return env_var_hint_for_validation_error(info.value, {BARE: "null", servers: value})

    assert servers in hint_for(MAX_ENV_JSON_DEPTH - 1)
    assert hint_for(MAX_ENV_JSON_DEPTH) == ""


def test_cli_config_path_resolves_beside_a_value_too_deep(decoder_too_deep, monkeypatch, tmp_path):
    other = tmp_path / "other.json"
    monkeypatch.setenv(LEAF, MARKER)
    monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(other))

    resolved = resolve_cli_config_path(None)

    assert (resolved.path, resolved.source) == (str(other), "env")


# ------------------------------------------------------------------ commands


def _config_files(tmp_path: Path) -> Path:
    """A valid config at both the default and an explicit path.

    ``status``, ``list`` and ``health`` stop at ``config_not_found`` before the
    runtime read when their file is absent.
    """
    document = json.dumps(
        {"enabled": True, "upstream_servers": {"sv": {"prefix": "sv", "command": "echo"}}}
    )
    default = Path.home() / ".memtomem" / "stm_proxy.json"
    default.parent.mkdir(parents=True, exist_ok=True)
    default.write_text(document, encoding="utf-8")
    explicit = tmp_path / "explicit.json"
    explicit.write_text(document, encoding="utf-8")
    return explicit


@pytest.mark.parametrize("command", [["status"], ["list"], ["health"]])
@pytest.mark.parametrize("with_config", [False, True], ids=["implicit", "explicit"])
def test_runtime_readers_name_the_variable_too_deep(
    decoder_too_deep, monkeypatch, tmp_path, command, with_config
):
    explicit = _config_files(tmp_path)
    monkeypatch.setenv(LEAF, MARKER)
    argv = [*command, *(["--config", str(explicit)] if with_config else []), "--json"]

    result = CliRunner().invoke(cli, argv)

    assert result.exception is None or isinstance(result.exception, SystemExit)
    document = json.loads(result.stdout)
    assert document["config_valid"] is False
    assert document["config_error"] == (
        "a MEMTOMEM_STM_* value is nested too deeply to parse "
        "(check one of: MEMTOMEM_STM_PROXY__TOOLGRAPH__ARGS)"
    )
    assert MARKER not in result.output


@pytest.mark.parametrize("command", [["gateway", "status"], ["gateway", "explain", "sv::x"]])
def test_gateway_commands_without_config_print_a_document(
    decoder_too_deep, monkeypatch, tmp_path, command
):
    # Before #1590 these raised while resolving the config path, before the
    # #1587 catch; the docs named it as the one exception.
    _config_files(tmp_path)
    monkeypatch.setenv(LEAF, MARKER)

    result = CliRunner().invoke(cli, [*command, "--json"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    document = json.loads(result.stdout)
    assert document["error"] == "config_invalid"
    assert document["message"] == (
        "runtime configuration invalid — the server cannot start: "
        "a MEMTOMEM_STM_* value is nested too deeply to parse "
        "(check one of: MEMTOMEM_STM_PROXY__TOOLGRAPH__ARGS)"
    )
    assert MARKER not in result.output


@pytest.mark.parametrize("command", [["stats"], ["tune"], ["doctor"], ["config", "validate"]])
def test_other_commands_do_not_raise_on_a_value_too_deep(
    decoder_too_deep, monkeypatch, tmp_path, command
):
    _config_files(tmp_path)
    monkeypatch.setenv(LEAF, MARKER)

    result = CliRunner().invoke(cli, [*command, "--json"])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    json.loads(result.stdout)
    assert MARKER not in result.output


def test_runtime_reader_keeps_every_candidate_for_a_value_too_deep(
    decoder_too_deep, monkeypatch, tmp_path
):
    # The decoder's limit is stack depth, so the overlay's probe of one
    # variable alone does not establish which one the full build failed on.
    explicit = _config_files(tmp_path)
    monkeypatch.setenv(LEAF, MARKER)
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__ENABLED", "false")

    result = CliRunner().invoke(cli, ["status", "--config", str(explicit), "--json"])

    assert json.loads(result.stdout)["config_error"] == (
        "a MEMTOMEM_STM_* value is nested too deeply to parse (check one of: "
        "MEMTOMEM_STM_PROXY__TOOLGRAPH__ARGS, MEMTOMEM_STM_SURFACING__ENABLED)"
    )


def test_stm_config_guards_a_dotenv_file_too(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f"{LEAF}={DEEP}\n", encoding="utf-8")

    with pytest.raises(SettingsError) as info:
        STMConfig(_env_file=env_file)  # type: ignore[call-arg]

    assert env_error_is_too_deep(info.value)


def test_runtime_reader_keeps_the_generic_wording_when_the_cause_is_other(
    decoder_too_deep, monkeypatch, tmp_path
):
    # The overlay finds the leaf too deep on its own, but settings stops at the
    # bare block's bad JSON first: the message follows the error's cause.
    explicit = _config_files(tmp_path)
    monkeypatch.setenv(BARE, "{bad")
    monkeypatch.setenv(LEAF, MARKER)

    result = CliRunner().invoke(cli, ["status", "--config", str(explicit), "--json"])

    document = json.loads(result.stdout)
    assert document["config_error"] == (
        "invalid MEMTOMEM_STM_* settings "
        "(check one of: MEMTOMEM_STM_PROXY, MEMTOMEM_STM_PROXY__TOOLGRAPH__ARGS)"
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="the real payload exceeds the Windows variable limit"
)
def test_tune_validates_a_real_server_entry_too_deep(monkeypatch, tmp_path, caplog):
    # The one real-payload command run: the overlay keeps the entry as its raw
    # string and validation fails on it. (The hint's attribution trials skip a
    # value already marked malformed; the test above covers its own read.)
    _config_files(tmp_path)
    monkeypatch.setenv(SERVER, DEEP)
    monkeypatch.setenv(SERVER + "__PREFIX", "sv")

    with caplog.at_level("DEBUG"):
        result = CliRunner().invoke(cli, ["tune", "--json"])

    assert isinstance(result.exception, SystemExit), result.exception
    document = json.loads(result.stdout)
    assert document["error"] == "config_invalid"
    assert "[[[[" not in result.output
    assert "[[[[" not in caplog.text


# ---------------------------------------------------------- the advisory hint
#
# A very long variable name nests the overlay fragment as many levels, and the
# hint walks that fragment (its memo key is a ``repr`` of it). Where Python
# gives up differs by version and platform, so the ``RecursionError`` is
# injected here.

BAD_VAR = "MEMTOMEM_STM_PROXY__DEFAULT_MAX_RESULT_CHARS"


@pytest.fixture
def fresh_hint_memo():
    config_module._hint_memo.clear()
    yield
    config_module._hint_memo.clear()


def _failing_overlay():
    overlay = collect_proxy_env_overrides({BAD_VAR: "nope"})
    with pytest.raises(ValidationError) as info:
        ProxyConfig.model_validate(overlay.fragment)
    return info.value, overlay


def _recurse(*args, **kwargs):
    raise RecursionError("injected hint recursion limit")


@pytest.mark.parametrize("step", ["_hint_memo_key", "_attribute_env_overrides"])
def test_env_hint_that_recurses_names_nothing(fresh_hint_memo, monkeypatch, step):
    error, overlay = _failing_overlay()
    with monkeypatch.context() as patched:
        patched.setattr(config_module, step, _recurse)
        assert config_module._env_override_hint(error, overlay) == ""

    # The failure is not memoized: the same failing state is measured again.
    assert BAD_VAR in config_module._env_override_hint(error, overlay)


@pytest.mark.parametrize("with_file", [True, False], ids=["file", "env-only"])
def test_load_reports_the_failure_without_a_hint_that_recursed(
    fresh_hint_memo, monkeypatch, tmp_path, caplog, with_file
):
    _, overlay = _failing_overlay()
    path = tmp_path / "stm_proxy.json"
    if with_file:
        path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config_module, "_attribute_env_overrides", _recurse)

    with caplog.at_level("WARNING"):
        result = ProxyConfig.load_from_file_with_status(path, env_overrides=overlay)

    reported = result.error if with_file else result.env_error
    assert reported is not None and "default_max_result_chars" in reported
    assert BAD_VAR not in caplog.text


@pytest.mark.parametrize("command", ["tune", "stats"])
def test_command_prints_its_document_when_the_hint_recursed(
    fresh_hint_memo, monkeypatch, tmp_path, command
):
    _config_files(tmp_path)
    monkeypatch.setenv(BAD_VAR, "nope")
    reached: list[bool] = []

    def recurse(*args, **kwargs):
        reached.append(True)
        _recurse()

    monkeypatch.setattr(config_module, "_hint_memo_key", recurse)

    result = CliRunner().invoke(cli, [command, "--json"])

    assert reached, "the command never asked for the hint"
    document = json.loads(result.stdout)
    if command == "tune":
        assert isinstance(result.exception, SystemExit), result.exception
        assert result.exit_code == 1
        assert document["error"] == "config_invalid"
    else:
        assert result.exit_code == 0, result.exception
        assert document["config_status"] == "invalid"

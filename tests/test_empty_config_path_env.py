"""An empty ``MEMTOMEM_STM_PROXY__CONFIG_PATH`` reads as unset in the CLI and the server (#1624).

The CLI already resolved an empty value to the default file
(``resolve_cli_config_path``, #848), while settings coerced it to
``Path(".")`` — the working directory — so the server never read the file the
CLI edits. The rule now lives on the environment side: an empty
``config_path`` coming from the environment is dropped, both from the
settings build (``STMConfig()``) and from the overlay that is merged over a
loaded file. A value given as an init kwarg, or stored in a config file, is
not an environment value and is left as it is.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import set_home

from memtomem_stm.cli._defaults import resolve_cli_config_path
from memtomem_stm.config import STMConfig, stm_config_for_cli
from memtomem_stm.proxy.config import ProxyConfig, collect_proxy_env_overrides
from memtomem_stm.server import _apply_proxy_file_config

FLAT = "MEMTOMEM_STM_PROXY__CONFIG_PATH"
BARE = "MEMTOMEM_STM_PROXY"
DEFAULT = ProxyConfig.model_fields["config_path"].default

FILE_SERVER = {
    "prefix": "fk",
    "transport": "stdio",
    "command": "file-server",
    "args": ["--from-file"],
}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home whose default config file enables the proxy and declares ``fake``."""
    home = tmp_path / "home"
    (home / ".memtomem").mkdir(parents=True)
    (home / ".memtomem" / "stm_proxy.json").write_text(
        json.dumps({"enabled": True, "upstream_servers": {"fake": FILE_SERVER}}),
        encoding="utf-8",
    )
    set_home(monkeypatch, home)
    monkeypatch.delenv(FLAT, raising=False)
    monkeypatch.delenv(BARE, raising=False)
    return home


EMPTY_SPELLINGS = [
    pytest.param({FLAT: ""}, id="flat"),
    pytest.param({BARE: '{"config_path": ""}'}, id="bare-payload"),
    pytest.param({FLAT.lower(): ""}, id="flat-lowercase"),
]


def _set(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


class TestSettingsBuild:
    @pytest.mark.parametrize("env", EMPTY_SPELLINGS)
    def test_an_empty_env_value_resolves_to_the_default(self, home, monkeypatch, env):
        _set(monkeypatch, env)

        assert STMConfig().proxy.config_path == DEFAULT

    @pytest.mark.parametrize("name", [FLAT, FLAT.lower()])
    def test_an_empty_flat_value_sets_nothing(self, home, monkeypatch, name):
        """As if unset, to the letter: ``proxy`` is not even a stated field."""
        unset_fields = STMConfig().model_fields_set
        monkeypatch.setenv(name, "")

        assert STMConfig().model_fields_set == unset_fields

    @pytest.mark.parametrize(
        "env",
        [
            pytest.param({BARE: "{}"}, id="empty-payload"),
            pytest.param({BARE: "{}", FLAT: ""}, id="empty-payload-and-empty-flat"),
            pytest.param({FLAT: "", FLAT.lower(): ""}, id="two-flat-spellings"),
            pytest.param({BARE: '{"config_path": ""}'}, id="payload-with-empty-path"),
            pytest.param(
                {FLAT: "", "MEMTOMEM_STM_PROXY__CACHE__ENABLED": "false"}, id="another-field"
            ),
        ],
    )
    def test_a_block_something_else_states_stays_stated(self, home, monkeypatch, env):
        """Only the empty flat path unstates ``proxy``. A bare payload — ``{}``
        included — or another field states the block, and dropping the path must
        not take that away. Two spellings of the path itself state nothing."""
        _set(monkeypatch, env)
        stated = "proxy" in STMConfig().model_fields_set

        assert stated is (env.keys() != {FLAT, FLAT.lower()})
        assert STMConfig().proxy.config_path == DEFAULT

    def test_a_non_empty_env_value_still_wins(self, home, monkeypatch, tmp_path):
        """Positive control: only the empty value is dropped."""
        other = tmp_path / "other.json"
        monkeypatch.setenv(FLAT, str(other))

        assert STMConfig().proxy.config_path == other

    def test_whitespace_is_not_empty(self, home, monkeypatch):
        """Only the exact empty string is unset — the CLI resolver tests the same."""
        monkeypatch.setenv(FLAT, " ")

        assert STMConfig().proxy.config_path == Path(" ")
        assert resolve_cli_config_path(None).source == "env"

    def test_the_rule_applies_to_the_winning_value(self, home, monkeypatch, tmp_path):
        """With a bare payload naming a file and an empty flat variable, the flat
        variable wins in settings and its empty value is dropped: the default, as
        the CLI resolver (which reads the same resolved fragment) says."""
        monkeypatch.setenv(BARE, json.dumps({"config_path": str(tmp_path / "x.json")}))
        monkeypatch.setenv(FLAT, "")

        assert STMConfig().proxy.config_path == DEFAULT
        assert resolve_cli_config_path(None).source == "default"

    @pytest.mark.parametrize("env", EMPTY_SPELLINGS)
    def test_cli_and_settings_name_the_same_file(self, home, monkeypatch, env):
        _set(monkeypatch, env)

        assert Path(resolve_cli_config_path(None).path) == STMConfig().proxy.config_path

    def test_an_empty_flag_is_not_an_environment_value(self, home, monkeypatch):
        """``--config ""`` reaches settings as an init kwarg through
        ``stm_config_for_cli``, and keeps meaning what it meant: the working
        directory, the same target the command's own file load resolves it to.
        Normalizing it would split the two. Completion under both readings is
        pinned in ``test_partial_env_upstream_override.py``."""
        resolved = resolve_cli_config_path("")

        assert (resolved.path, resolved.source) == ("", "flag")
        assert stm_config_for_cli(resolved.path).proxy.config_path == Path(".")
        assert Path(resolved.path) == Path(".")


class TestOverlay:
    @pytest.mark.parametrize("env", EMPTY_SPELLINGS)
    def test_the_overlay_carries_no_empty_config_path(self, home, monkeypatch, env):
        _set(monkeypatch, env)

        assert "config_path" not in collect_proxy_env_overrides().fragment

    def test_a_non_empty_overlay_value_is_kept(self, home, monkeypatch, tmp_path):
        monkeypatch.setenv(FLAT, str(tmp_path / "x.json"))

        assert collect_proxy_env_overrides().fragment["config_path"] == str(tmp_path / "x.json")

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param("collected", id="collected"),
            pytest.param({"config_path": ""}, id="plain-dict"),
        ],
    )
    def test_a_loaded_file_keeps_its_path(self, home, monkeypatch, overrides):
        monkeypatch.setenv(FLAT, "")
        if overrides == "collected":
            overrides = collect_proxy_env_overrides()
        path = home / ".memtomem" / "stm_proxy.json"

        status = ProxyConfig.load_from_file_with_status(
            path, env_overrides=overrides, missing_ok=False
        )

        assert status.error is None
        assert status.config is not None
        assert status.config.config_path == DEFAULT  # the field default, not "."

    @pytest.mark.parametrize(
        "overrides",
        [
            pytest.param("collected", id="collected"),
            pytest.param({"config_path": ""}, id="plain-dict"),
        ],
    )
    def test_a_file_that_names_its_own_path_keeps_it(self, home, monkeypatch, tmp_path, overrides):
        monkeypatch.setenv(FLAT, "")
        if overrides == "collected":
            overrides = collect_proxy_env_overrides()
        stored = tmp_path / "stored.json"
        path = tmp_path / "named.json"
        path.write_text(json.dumps({"config_path": str(stored)}), encoding="utf-8")

        status = ProxyConfig.load_from_file_with_status(
            path, env_overrides=overrides, missing_ok=False
        )

        assert status.config is not None
        assert status.config.config_path == stored

    def test_a_non_string_overlay_value_is_reported_not_raised(self, home):
        """The empty check must not compare an arbitrary object: validation
        reports a bad ``config_path`` as a load error, and an ``__eq__`` that
        raises must not pre-empt it."""

        class Hostile:
            def __eq__(self, other: object) -> bool:
                raise ValueError("compared")

            __hash__ = object.__hash__

        path = home / ".memtomem" / "stm_proxy.json"

        status = ProxyConfig.load_from_file_with_status(
            path, env_overrides={"config_path": Hostile()}, missing_ok=False
        )

        assert status.config is None
        assert status.error_kind == "invalid"

    @pytest.mark.parametrize("method", ["__bool__", "__len__", "__eq__"])
    def test_a_str_subclass_is_not_read_as_empty(self, home, method):
        """Only an exact ``str`` is compared: a subclass whose truth, length or
        equality lies or raises must neither be dropped nor raise, and validation
        keeps it as the path it spells."""

        def lie(self: str, *args: object) -> object:
            if method == "__eq__":
                raise ValueError("compared")
            return False if method == "__bool__" else 0

        Lying = type("Lying", (str,), {method: lie, "__hash__": str.__hash__})
        path = home / ".memtomem" / "stm_proxy.json"

        status = ProxyConfig.load_from_file_with_status(
            path, env_overrides={"config_path": Lying("overlay.json")}, missing_ok=False
        )

        assert status.config is not None
        assert status.config.config_path == Path("overlay.json")

    def test_an_empty_path_stored_in_a_file_is_not_an_environment_value(self, home, tmp_path):
        path = tmp_path / "empty-path.json"
        path.write_text(json.dumps({"config_path": ""}), encoding="utf-8")

        status = ProxyConfig.load_from_file_with_status(path, missing_ok=False)

        assert status.config is not None
        assert status.config.config_path == Path(".")


class TestServerStartup:
    @pytest.mark.parametrize("env", EMPTY_SPELLINGS)
    def test_the_server_reads_the_default_file(self, home, monkeypatch, env):
        """The #1624 symptom: the server's load hit a directory and started on
        the environment and defaults. It now loads the file the CLI edits."""
        _set(monkeypatch, env)
        config = STMConfig()

        error = _apply_proxy_file_config(config, collect_proxy_env_overrides()).error

        assert error is None
        assert config.proxy.config_path == DEFAULT
        assert config.proxy.enabled is True
        assert set(config.proxy.upstream_servers) == {"fake"}

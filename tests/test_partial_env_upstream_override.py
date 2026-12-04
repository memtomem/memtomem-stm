"""Per-field env overrides of a file-declared upstream server (#835).

``MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__<FIELD>`` is the documented
``env > file > defaults`` shape, but pydantic-settings validates the fragment it
builds from the environment on its own, where a server carrying one field has no
``prefix`` — so overriding one field of a server the FILE declares made
``STMConfig()`` refuse to construct, at server startup and at every ``STMConfig()``
in the CLI. ``UpstreamServerCompletionSource`` supplies the file's entry for the
server names the environment mentions, below the env source.

The four shapes the fix has to keep working — file-only, env-only, file plus a
complete env server, file plus a partial override — are pinned as a matrix,
observed both at the settings parse and after the lifespan's file merge.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from helpers import bounded_outcome, set_home
from pydantic import ValidationError

from memtomem_stm.config import STMConfig, stm_config_for_cli
from memtomem_stm.proxy.config import (
    ProxyConfig,
    collect_proxy_env_overrides,
    draft_upstream_servers,
    env_var_hint_for_validation_error,
)
from memtomem_stm.server import _apply_proxy_file_config

FILE_SERVER = {
    "prefix": "fk",
    "transport": "stdio",
    "command": "file-server",
    "args": ["--from-file"],
}


def write_config(tmp_path: Path, servers: dict[str, object]) -> Path:
    path = tmp_path / "stm_proxy.json"
    path.write_text(json.dumps({"enabled": True, "upstream_servers": servers}), encoding="utf-8")
    return path


class TestPartialOverrideOfFileDeclaredServer:
    def test_settings_parse_completes_the_server_from_the_file(self, tmp_path, monkeypatch):
        """The #835 reproduction: this raised ``prefix Field required``."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        server = STMConfig().proxy.upstream_servers["fake"]

        assert server.command == "env-server"  # env wins over the file's value
        assert server.prefix == "fk"  # the file supplies what the env omitted
        assert server.args == ["--from-file"]  # untouched file fields survive

    def test_aggregate_json_payload_is_completed_too(self, tmp_path, monkeypatch):
        """A whole-map payload is the other documented spelling of an override,
        and lands in the same fragment — so it is completed the same way."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS", json.dumps({"fake": {"command": "env-server"}})
        )

        server = STMConfig().proxy.upstream_servers["fake"]

        assert (server.prefix, server.command) == ("fk", "env-server")

    def test_lifespan_merge_agrees_with_the_settings_parse(self, tmp_path, monkeypatch):
        """Both halves resolve the same override, so the swap is a no-op on
        content — the completion did not invent a config the load path rejects."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        config = STMConfig()
        from_parse = config.proxy.upstream_servers["fake"].model_dump()
        assert _apply_proxy_file_config(config, collect_proxy_env_overrides()).error is None

        assert config.proxy.upstream_servers["fake"].model_dump() == from_parse


class TestFourShapeMatrix:
    """Every file/env combination, at the settings parse AND after the merge.

    ``STMConfig()`` deliberately does NOT gain the file's own upstreams — the
    config-source boundary keeps those arriving through the load path — so the
    two observation points differ for the file-only shapes, and the expectation
    names each separately rather than folding them together.
    """

    @pytest.mark.parametrize(
        ("file_servers", "env", "expected_parse", "expected_merged"),
        [
            pytest.param(
                {"fake": FILE_SERVER},
                {},
                {},
                {"fake": ("fk", "file-server")},
                id="file-only",
            ),
            pytest.param(
                None,
                {"UPSTREAM_SERVERS__EV__PREFIX": "ev", "UPSTREAM_SERVERS__EV__COMMAND": "env-cmd"},
                {"ev": ("ev", "env-cmd")},
                {"ev": ("ev", "env-cmd")},
                id="env-only-complete",
            ),
            pytest.param(
                {"fake": FILE_SERVER},
                {"UPSTREAM_SERVERS__EV__PREFIX": "ev", "UPSTREAM_SERVERS__EV__COMMAND": "env-cmd"},
                {"ev": ("ev", "env-cmd")},
                {"fake": ("fk", "file-server"), "ev": ("ev", "env-cmd")},
                id="file-plus-complete-env-server",
            ),
            pytest.param(
                {"fake": FILE_SERVER},
                {"UPSTREAM_SERVERS__FAKE__COMMAND": "env-server"},
                {"fake": ("fk", "env-server")},
                {"fake": ("fk", "env-server")},
                id="file-plus-partial-override",
            ),
        ],
    )
    def test_shape(self, tmp_path, monkeypatch, file_servers, env, expected_parse, expected_merged):
        path = (
            write_config(tmp_path, file_servers)
            if file_servers is not None
            else tmp_path / "absent.json"
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        for suffix, value in env.items():
            monkeypatch.setenv(f"MEMTOMEM_STM_PROXY__{suffix}", value)

        config = STMConfig()
        assert {
            name: (s.prefix, s.command) for name, s in config.proxy.upstream_servers.items()
        } == expected_parse

        _apply_proxy_file_config(config, collect_proxy_env_overrides())

        assert {
            name: (s.prefix, s.command) for name, s in config.proxy.upstream_servers.items()
        } == expected_merged


class TestIncompleteEnvServerStillFailsLoudly:
    """The completion must not turn a genuinely incomplete server into a
    silently-degraded one: with no file entry to complete it, ``STMConfig()``
    still refuses, and the hint names the variable the operator has to edit —
    which for a missing field is never the field the error reports."""

    def test_no_file_at_all(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert caught.value.errors()[0]["loc"] == ("proxy", "upstream_servers", "gh", "prefix")
        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND)"
        )

    def test_file_exists_without_that_server(self, tmp_path, monkeypatch):
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        with pytest.raises(ValidationError):
            STMConfig()

    def test_aggregate_payload_hint_names_the_payload_var(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS", json.dumps({"gh": {"command": "x"}})
        )

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS)"
        )

    def test_hint_skips_a_variable_that_touched_another_subtree(self, tmp_path, monkeypatch):
        """An innocent var elsewhere in the namespace is not implicated — a
        false name costs the operator the debugging session the hint exists to
        save."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CACHE__ENABLED", "false")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        hint = env_var_hint_for_validation_error(caught.value)
        assert "CACHE__ENABLED" not in hint
        assert "UPSTREAM_SERVERS__GH__COMMAND" in hint

    def test_hint_names_a_bad_scalar_at_its_own_location(self, monkeypatch):
        """The non-``missing`` shape resolves at the error location itself."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CACHE__ENABLED", "notabool")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY__CACHE__ENABLED)"
        )

    def test_hint_is_empty_for_a_non_validation_error(self) -> None:
        assert env_var_hint_for_validation_error(RuntimeError("boom")) == ""

    def test_hint_skips_an_aggregate_payload_that_declares_no_upstreams(
        self, tmp_path, monkeypatch
    ):
        """A payload var sitting ABOVE the incomplete entry is only implicated
        when it actually reaches it. A `MEMTOMEM_STM_PROXY` block carrying only
        cache settings did not declare the server and must not be blamed for
        it."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", json.dumps({"cache": {"enabled": False}}))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "x")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND)"
        )

    def test_hint_skips_a_variable_a_later_payload_overwrote(self, tmp_path, monkeypatch):
        """Settings resolves a mapping parent and a deeper child last-one-wins,
        so the aggregate here replaced the per-field variable's whole subtree.
        Naming that variable sends the operator to edit a value that is not in
        the config at all."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "old")
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS", json.dumps({"gh": {"command": "new"}})
        )

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS)"
        )

    def test_hint_matches_a_payload_field_key_the_way_settings_does(self, tmp_path, monkeypatch):
        """An error location reports a model field by its DECLARED name, while
        the payload may spell it any way settings accepts. Comparing raw keys
        left this hint empty for a variable that plainly declared the server."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY", json.dumps({"UPSTREAM_SERVERS": {"gh": {"command": "x"}}})
        )

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY)"
        )

    def test_hint_names_an_aggregate_payload_that_does_declare_the_server(
        self, tmp_path, monkeypatch
    ):
        """The positive control: the same shape, with a payload that does reach
        the entry, must still be named — otherwise the test above would pass
        against a helper that had simply stopped naming payload vars."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY", json.dumps({"upstream_servers": {"gh": {"command": "x"}}})
        )

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert env_var_hint_for_validation_error(caught.value) == (
            " (env var(s) implicated: MEMTOMEM_STM_PROXY)"
        )


_needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


# Both config steps startup takes, in a child that can be killed: each one reads
# the FIFO, so either regressing to a blocking open must not hang the suite.
_STARTUP_STEPS_ON_A_FIFO = """
import json
from pydantic import ValidationError
from memtomem_stm.config import STMConfig
from memtomem_stm.proxy.config import collect_proxy_env_overrides
from memtomem_stm.server import _apply_proxy_file_config

def fake(config):
    server = config.proxy.upstream_servers["fake"]
    return [server.prefix, server.command]

try:
    config = STMConfig()
except ValidationError as exc:
    first = exc.errors()[0]
    print(json.dumps({"invalid": [first["type"], list(first["loc"])]}))
else:
    parsed = fake(config)
    error = _apply_proxy_file_config(config, collect_proxy_env_overrides()).error
    print(json.dumps({"parsed": parsed, "error": error, "merged": fake(config)}))
"""


class TestCompletionSourceIsInert:
    """Failure modes of the completion all resolve to "contribute nothing",
    leaving the pre-#835 behavior rather than a new way for a config to break."""

    @pytest.mark.parametrize(
        ("content", "shape"),
        [("{not json", "malformed-json"), ("[]", "non-object-root"), ("{}", "no-upstreams-key")],
    )
    def test_unusable_file_contributes_nothing(self, tmp_path, monkeypatch, content, shape):
        """The error must be the untouched env fragment's own — a different one
        would mean the completion contributed something out of a file it should
        not have been able to read."""
        path = tmp_path / "stm_proxy.json"
        path.write_text(content, encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
            (("proxy", "upstream_servers", "fake", "prefix"), "missing")
        ], shape

    def test_a_directory_in_place_of_the_file_contributes_nothing(self, tmp_path, monkeypatch):
        """A directory is refused as not a regular file, an ``OSError`` like any
        other failed read of the file."""
        path = tmp_path / "stm_proxy.json"
        path.mkdir()
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert caught.value.errors()[0]["type"] == "missing"

    @_needs_fifo
    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            (
                {"PREFIX": "ev", "COMMAND": "env-server"},
                {
                    "parsed": ["ev", "env-server"],
                    "error": "OSError",
                    "merged": ["ev", "env-server"],
                },
            ),
            (
                {"PREFIX": "ev"},
                {"parsed": ["ev", ""], "error": "OSError", "merged": ["ev", ""]},
            ),
            (
                {"COMMAND": "env-server"},
                {"invalid": ["missing", ["proxy", "upstream_servers", "fake", "prefix"]]},
            ),
        ],
        ids=["prefix-and-command", "prefix-only", "command-only"],
    )
    def test_a_fifo_in_place_of_the_file_contributes_nothing(self, tmp_path, env, expected):
        """#1651: a FIFO with no writer held ``STMConfig()`` in ``open()``."""
        path = tmp_path / "stm_proxy.json"
        os.mkfifo(path)
        child_env = {"MEMTOMEM_STM_PROXY__CONFIG_PATH": str(path)}
        for field, value in env.items():
            child_env[f"MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__{field}"] = value

        outcome = bounded_outcome(_STARTUP_STEPS_ON_A_FIFO, env=child_env)

        assert json.loads(outcome) == expected

    def test_explicit_proxy_argument_wins_wholesale(self, tmp_path, monkeypatch):
        """An explicit ``proxy=`` object replaces the field, so there is no env
        fragment left to complete — and the file must not leak into it."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        config = STMConfig(proxy=ProxyConfig(enabled=True))

        assert config.proxy.upstream_servers == {}

    def test_server_name_is_matched_without_case_folding(self, tmp_path, monkeypatch):
        """Settings does not fold mapping keys, and the environment always
        yields a lower-cased name — so a file server spelled ``Fake`` is not
        completed by ``…__FAKE__…``, the same way the load path's deep merge
        would keep them as two distinct servers."""
        path = write_config(tmp_path, {"Fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert caught.value.errors()[0]["loc"] == ("proxy", "upstream_servers", "fake", "prefix")

    def test_an_invalid_file_entry_is_not_merged_in(self, tmp_path, monkeypatch):
        """The file's entry is emitted only when the COMPLETED server
        validates, so an invalid top-level file field cannot fail a
        construction the environment completes alone. (A nested one can: see
        ``TestEligibilityIsOneLevelDeep``.) The file's `args` here is not a
        list."""
        path = write_config(tmp_path, {"fake": {"prefix": "fk", "args": 7}})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__PREFIX", "ev")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-cmd")

        server = STMConfig().proxy.upstream_servers["fake"]

        assert (server.prefix, server.command) == ("ev", "env-cmd")
        assert server.args == []  # the file's broken value was never consulted

    def test_an_invalid_file_entry_leaves_the_original_error_intact(self, tmp_path, monkeypatch):
        """The converse, so the gate is not mistaken for "never fail": this
        entry needs the file and the file's entry is invalid, so the completion
        contributes nothing and the operator keeps the error they already had —
        the missing `prefix`, NOT a new one about the file's `args`. Pinning the
        error's identity is the point; asserting only that something raised
        would pass while the completion swapped one failure for another."""
        path = write_config(tmp_path, {"fake": {"prefix": "fk", "args": 7}})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-cmd")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
            (("proxy", "upstream_servers", "fake", "prefix"), "missing")
        ]

    def test_a_valid_fragment_still_gets_the_file_fields_it_omitted(self, tmp_path, monkeypatch):
        """Per-field layering does not begin at `prefix`. An override of an
        OPTIONAL field leaves a fragment that validates on its own, and the file
        still has the rest of the server to give — asking whether the env
        fragment alone validates would drop it."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__PREFIX", "ev")

        server = STMConfig().proxy.upstream_servers["fake"]

        assert server.prefix == "ev"  # env wins
        assert (server.command, server.args) == ("file-server", ["--from-file"])

    def test_a_higher_precedence_source_completing_the_server_is_not_overridden(
        self, tmp_path, monkeypatch
    ):
        """Init kwargs outrank both the environment and this source. When they
        already complete the server, an invalid file entry must not be merged
        underneath and fail a construction that worked."""
        path = write_config(tmp_path, {"fake": {"prefix": "file", "args": 7}})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "x")

        config = STMConfig(proxy={"upstream_servers": {"fake": {"prefix": "init"}}})

        assert config.proxy.upstream_servers["fake"].prefix == "init"

    def test_an_empty_env_config_path_completes_from_the_default_file(self, tmp_path, monkeypatch):
        """An empty ``CONFIG_PATH`` reads as unset (#1624): the running config
        names the default file, so completion reads that file too."""
        default_home = tmp_path / "home"
        (default_home / ".memtomem").mkdir(parents=True)
        (default_home / ".memtomem" / "stm_proxy.json").write_text(
            json.dumps({"upstream_servers": {"fake": FILE_SERVER}}), encoding="utf-8"
        )
        set_home(monkeypatch, default_home)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", "")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        server = STMConfig().proxy.upstream_servers["fake"]

        assert (server.prefix, server.command) == ("fk", "env-server")

    def test_an_empty_init_config_path_is_honored_not_replaced_by_the_default(
        self, tmp_path, monkeypatch
    ):
        """An init ``config_path=""`` resolves to ``Path(".")``. Treating it as
        absent would complete a server out of the default file, which the
        running config does not name."""
        default_home = tmp_path / "home"
        (default_home / ".memtomem").mkdir(parents=True)
        (default_home / ".memtomem" / "stm_proxy.json").write_text(
            json.dumps({"upstream_servers": {"fake": FILE_SERVER}}), encoding="utf-8"
        )
        set_home(monkeypatch, default_home)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        with pytest.raises(ValidationError):
            STMConfig(proxy={"config_path": ""})  # type: ignore[arg-type]

    def test_the_default_path_is_used_when_no_config_path_is_set(self, tmp_path, monkeypatch):
        """The positive control for the case above — without it, that test
        would pass just as well if the default were never consulted at all."""
        default_home = tmp_path / "home"
        (default_home / ".memtomem").mkdir(parents=True)
        (default_home / ".memtomem" / "stm_proxy.json").write_text(
            json.dumps({"upstream_servers": {"fake": FILE_SERVER}}), encoding="utf-8"
        )
        set_home(monkeypatch, default_home)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        server = STMConfig().proxy.upstream_servers["fake"]

        assert (server.prefix, server.command) == ("fk", "env-server")

    def test_file_upstreams_do_not_leak_when_env_touches_another_field(self, tmp_path, monkeypatch):
        """The boundary: only env-mentioned server NAMES are completed. A var
        elsewhere under ``proxy`` must not pull the file's upstreams into the
        settings parse, which would bypass the load path's advisories."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CACHE__ENABLED", "false")

        assert STMConfig().proxy.upstream_servers == {}


class TestEligibilityIsOneLevelDeep:
    """The completion's check replaces a nested block whole, where the real
    layering merges it key by key (#1603). Each nested-block case here would
    come out differently with a deep-merge check, which is why the docs state
    the condition and the check stays shallow."""

    ORIGIN = {"source": {"kind": "k"}}

    @staticmethod
    def _env(monkeypatch, path, **fields):
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        for field, value in fields.items():
            monkeypatch.setenv(f"MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__{field}", value)

    @staticmethod
    def _locs(caught):
        errors = caught.value.errors()
        assert all(e["loc"][:3] == ("proxy", "upstream_servers", "gh") for e in errors), errors
        return sorted((e["loc"][3:], e["type"]) for e in errors)

    def test_a_nested_override_alone_gets_the_file_entry_refused(self, tmp_path, monkeypatch):
        """The docs' `origin` example: the variable's `origin` has no
        `source`, so the check refuses the file's entry, which has one."""
        path = write_config(tmp_path, {"gh": {"prefix": "gh", "origin": self.ORIGIN}})
        self._env(monkeypatch, path, ORIGIN__IMPORTED_AT="2026-01-01T00:00:00Z")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert self._locs(caught) == [
            (("origin", "source"), "missing"),
            (("prefix",), "missing"),
        ]

    def test_the_refusal_holds_even_when_the_env_gives_the_prefix(self, tmp_path, monkeypatch):
        path = write_config(tmp_path, {"gh": {"prefix": "gh", "origin": self.ORIGIN}})
        self._env(monkeypatch, path, PREFIX="gh", ORIGIN__IMPORTED_AT="2026-01-01T00:00:00Z")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert self._locs(caught) == [(("origin", "source"), "missing")]

    def test_an_accepted_entry_can_fail_on_a_nested_value_the_env_hid(self, tmp_path, monkeypatch):
        """The env's `selective` block hides the file's invalid `json_depth`
        from the check, so the entry is supplied and the real layering then
        fails on it, although the same variables build over a file entry
        without that invalid value."""
        path = write_config(tmp_path, {"gh": {"prefix": "gh", "selective": {"json_depth": 0}}})
        self._env(monkeypatch, path, PREFIX="gh", SELECTIVE__MAX_PENDING="5")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert self._locs(caught) == [(("selective", "json_depth"), "greater_than")]

        write_config(tmp_path, {"gh": {"prefix": "gh"}})
        assert STMConfig().proxy.upstream_servers["gh"].selective.max_pending == 5

    @pytest.mark.parametrize("repair", ["init", "dotenv"])
    def test_a_higher_precedence_repair_keeps_the_file_prefix(self, tmp_path, monkeypatch, repair):
        """Why the check is not a deep merge: it does not see init kwargs or a
        dotenv file, which here replace the file's invalid `json_depth`. A deep
        check would refuse the entry and lose the file's `prefix`."""
        path = write_config(tmp_path, {"gh": {"prefix": "gh", "selective": {"json_depth": 0}}})
        self._env(monkeypatch, path, SELECTIVE__MAX_PENDING="5")
        if repair == "init":
            config = STMConfig(proxy={"upstream_servers": {"gh": {"selective": {"json_depth": 7}}}})
        else:
            dotenv = tmp_path / ".env"
            dotenv.write_text(
                "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__SELECTIVE__JSON_DEPTH=7\n",
                encoding="utf-8",
            )
            config = STMConfig(_env_file=str(dotenv))

        server = config.proxy.upstream_servers["gh"]
        assert server.prefix == "gh"
        assert (server.selective.json_depth, server.selective.max_pending) == (7, 5)

    def test_each_server_is_judged_on_its_own(self, tmp_path, monkeypatch):
        """A refused entry does not keep a sibling's eligible entry out."""
        path = write_config(
            tmp_path,
            {
                "bad": {"prefix": "bad", "command": "file-bad", "args": 7},
                "good": {"prefix": "good", "command": "file-good"},
            },
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__BAD__PREFIX", "bad")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GOOD__COMMAND", "env-good")

        servers = STMConfig().proxy.upstream_servers

        assert (servers["bad"].prefix, servers["bad"].command) == ("bad", "")
        assert (servers["good"].prefix, servers["good"].command) == ("good", "env-good")


class TestCliConfigPathInjection:
    """``stm_config_for_cli`` threads a command's ``--config`` into the build (#839).

    The CLI flag used to be invisible to ``STMConfig()``, so STMConfig-backed
    checks resolved a different file than the command's own proxy checks.
    """

    def test_explicit_path_beats_env_config_path(self, tmp_path, monkeypatch):
        """The #839 repro: the flag's file declares the server the env
        overrides per field, so completion must read the FLAG's file even
        when ``CONFIG_PATH`` names another."""
        flag = write_config(tmp_path, {"fake": FILE_SERVER})
        other = tmp_path / "other.json"
        other.write_text(json.dumps({"enabled": True, "upstream_servers": {}}), encoding="utf-8")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(other))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        config = stm_config_for_cli(flag)

        assert config.proxy.config_path == flag
        server = config.proxy.upstream_servers["fake"]
        assert server.command == "env-server"  # env still wins per field
        assert server.prefix == "fk"  # completed from the FLAG's file

    def test_none_keeps_the_env_config_path_governing(self, tmp_path, monkeypatch):
        """No explicit flag → the bare construction, where ``CONFIG_PATH``
        keeps working exactly as before."""
        path = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(path))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND", "env-server")

        config = stm_config_for_cli(None)

        assert config.proxy.config_path == path
        assert config.proxy.upstream_servers["fake"].prefix == "fk"

    def test_init_dict_deep_merges_with_the_env_fragment(self, tmp_path, monkeypatch):
        """The mechanism the fix rides on: pydantic-settings deep-merges a
        PLAIN init dict over the env fragment, so injecting ``config_path``
        must not clobber env-provided ``proxy`` fields. If a pydantic-settings
        upgrade changes this, this test screams before the CLI misbehaves."""
        flag = write_config(tmp_path, {"fake": FILE_SERVER})
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__ENABLED", "true")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONSUMER_MODEL", "claude-sonnet-5")

        config = stm_config_for_cli(flag)

        assert config.proxy.config_path == flag  # init wins for its own key
        assert config.proxy.enabled is True  # env siblings survive the merge
        assert config.proxy.consumer_model == "claude-sonnet-5"


class TestBareBlockPayloadCovering:
    """#840's sibling at the ``STMConfig()`` level: a field's own env var
    (``MEMTOMEM_STM_PROXY`` as one JSON payload) is the BASE that exploded
    deeper variables deep-update, so it never covers them — in either order.
    The hint's live filter must keep the deeper variable nameable."""

    def test_broken_deeper_variable_stays_named_beside_a_later_bare_payload(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CACHE__MAX_ENTRIES", "-1")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", json.dumps({"cache": {"max_entries": 5}}))

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        assert caught.value.errors()[0]["loc"] == ("proxy", "cache", "max_entries")
        assert "MEMTOMEM_STM_PROXY__CACHE__MAX_ENTRIES" in env_var_hint_for_validation_error(
            caught.value
        )

    def test_scalar_root_variable_still_covers_its_ignored_descendant(self, tmp_path, monkeypatch):
        """The base-payload exemption is about OBJECT payloads: a scalar root
        value genuinely discards a descendant settings ignores, and the hint
        must not resurrect it (codex review of #845)."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_LOG_LEVEL__IGNORED", "DEBUG")
        monkeypatch.setenv("MEMTOMEM_STM_LOG_LEVEL", "INVALID")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        hint = env_var_hint_for_validation_error(caught.value)
        assert "MEMTOMEM_STM_LOG_LEVEL" in hint
        assert "IGNORED" not in hint

    def test_scalar_root_with_object_looking_value_still_covers(self, tmp_path, monkeypatch):
        """codex #845 R2: `'{}'` on a scalar field resolves to the STRING —
        json-looking is not object-payload. The ignored descendant must not
        be resurrected, in either order."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_LOG_LEVEL__IGNORED", "DEBUG")
        monkeypatch.setenv("MEMTOMEM_STM_LOG_LEVEL", "{}")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        hint = env_var_hint_for_validation_error(caught.value)
        assert "MEMTOMEM_STM_LOG_LEVEL" in hint
        assert "IGNORED" not in hint

    @pytest.mark.parametrize(
        ("parent", "child"),
        [
            ("MEMTOMEM_STM_PROXY", "MEMTOMEM_STM_PROXY__ENABLED"),
            ("MEMTOMEM_STM_PROXY__CACHE", "MEMTOMEM_STM_PROXY__CACHE__ENABLED"),
        ],
        ids=["root-parent", "nested-parent"],
    )
    def test_descendant_of_a_non_mapping_parent_is_dead_in_either_order(
        self, tmp_path, monkeypatch, parent, child
    ):
        """codex #845 R2: settings ignores descendants of a non-mapping
        parent regardless of environment order — the hint must not name the
        ignored descendant (the parent-first order is the one the plain
        later-covers rule missed)."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv(parent, "[]")
        monkeypatch.setenv(child, "true")

        with pytest.raises(ValidationError) as caught:
            STMConfig()

        hint = env_var_hint_for_validation_error(caught.value)
        assert parent in hint
        assert "ENABLED" not in hint


class TestLogStmConfigFailure:
    """``log_stm_config_failure`` — the one consistent line for a failing bare
    ``STMConfig()`` (#847). Logging only: every caller keeps its own failure
    path (re-raise into an outer barrier, degrade, exit)."""

    def test_one_warning_naming_the_implicated_var(self, tmp_path, monkeypatch, caplog):
        import logging

        from memtomem_stm.config import log_stm_config_failure

        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "hunter2-cmd")
        with pytest.raises(ValidationError) as caught:
            STMConfig()

        probe = logging.getLogger("test.log_stm_config_failure")
        with caplog.at_level(logging.WARNING, logger=probe.name):
            log_stm_config_failure(caught.value, logger=probe, context="running the probe")

        records = [r for r in caplog.records if r.name == probe.name]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        message = records[0].getMessage()
        assert "running the probe" in message
        assert "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND" in message
        # The attached exception is the SUPPLIED one — `exc_info=True` would
        # capture the ambient exception, which is None outside an `except`
        # block and would silently drop the traceback (review round 2).
        assert records[0].exc_info is not None
        assert records[0].exc_info[1] is caught.value
        # Names only, never values — in the hint and in the attached traceback
        # (STMConfig sets hide_input_in_errors at the root).
        assert "hunter2-cmd" not in caplog.text

    def test_a_hostile_variable_name_is_escaped(self, tmp_path, monkeypatch, caplog):
        # The hint names the operator's own variables; a newline or a bidi
        # control in one must not forge or reorder the log line (#1166).
        import logging

        from memtomem_stm.config import log_stm_config_failure

        # Upper case throughout: Windows upper-cases environment variable names.
        name = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH\nSUCCESS\u202e__COMMAND"
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(tmp_path / "absent.json"))
        monkeypatch.setenv(name, "gh")
        with pytest.raises(ValidationError) as caught:
            STMConfig()

        probe = logging.getLogger("test.log_stm_config_failure.hostile")
        with caplog.at_level(logging.WARNING, logger=probe.name):
            log_stm_config_failure(caught.value, logger=probe, context="probing", exc_info=False)

        [record] = [r for r in caplog.records if r.name == probe.name]
        message = record.getMessage()
        assert "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH\\u000ASUCCESS\\u202E__COMMAND" in message
        assert "\n" not in message and "\u202e" not in message

    def test_non_validation_error_keeps_a_coherent_line(self, caplog):
        import logging

        from memtomem_stm.config import log_stm_config_failure

        probe = logging.getLogger("test.log_stm_config_failure.other")
        with caplog.at_level(logging.WARNING, logger=probe.name):
            log_stm_config_failure(
                RuntimeError("boom"), logger=probe, context="resolving hook runtime policy"
            )

        [record] = [r for r in caplog.records if r.name == probe.name]
        # env_var_hint_for_validation_error returns "" here — no dangling
        # format artifacts.
        assert record.getMessage() == (
            "invalid MEMTOMEM_STM_* configuration while resolving hook runtime policy"
        )


class TestDraftUpstreamServers:
    """``draft_upstream_servers`` stands in for a config not yet written (#1604)."""

    ENV = "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__FAKE__COMMAND"

    def test_a_draft_completes_an_override_for_its_own_absent_path(self, tmp_path, monkeypatch):
        absent = tmp_path / "absent.json"
        monkeypatch.setenv(self.ENV, "env-server")

        with draft_upstream_servers(absent, {"fake": FILE_SERVER}):
            server = stm_config_for_cli(absent).proxy.upstream_servers["fake"]

        assert server.command == "env-server"
        assert server.prefix == "fk"

    def test_a_draft_does_not_replace_another_paths_file(self, tmp_path, monkeypatch):
        other = write_config(tmp_path, {"fake": {**FILE_SERVER, "prefix": "fromfile"}})
        monkeypatch.setenv(self.ENV, "env-server")

        with draft_upstream_servers(tmp_path / "absent.json", {"fake": FILE_SERVER}):
            server = stm_config_for_cli(other).proxy.upstream_servers["fake"]

        assert server.prefix == "fromfile"

    def test_the_draft_is_gone_after_the_block(self, tmp_path, monkeypatch):
        absent = tmp_path / "absent.json"
        monkeypatch.setenv(self.ENV, "env-server")

        with pytest.raises(RuntimeError):
            with draft_upstream_servers(absent, {"fake": FILE_SERVER}):
                raise RuntimeError("leaves the block by an exception")

        with pytest.raises(ValidationError, match="prefix"):
            stm_config_for_cli(absent)

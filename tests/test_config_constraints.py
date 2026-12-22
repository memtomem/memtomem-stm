"""Tests that unsafe config values are rejected by pydantic validators."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from memtomem_stm.config import (
    DaemonConfig,
    HookConfig,
    LangfuseConfig,
    OtlpExportConfig,
    STMConfig,
    _is_loopback_host,
)
from memtomem_stm.proxy.config import (
    AutoIndexConfig,
    ExtractionConfig,
    HybridConfig,
    LLMCompressorConfig,
    LLMProvider,
    OriginSource,
    ProxyConfig,
    RelevanceScorerConfig,
    SelectiveConfig,
    ToolgraphConfig,
    UpstreamOrigin,
    UpstreamServerConfig,
)
from memtomem_stm.surfacing.config import SurfacingConfig


class TestProxyNumericConstraints:
    def test_llm_compressor_rejects_nonpositive_max_tokens(self) -> None:
        with pytest.raises(ValidationError):
            LLMCompressorConfig(max_tokens=0)
        with pytest.raises(ValidationError):
            LLMCompressorConfig(max_tokens=-10)

    def test_selective_json_depth_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            SelectiveConfig(json_depth=0)
        with pytest.raises(ValidationError):
            SelectiveConfig(json_depth=-1)
        SelectiveConfig(json_depth=1)  # minimum valid

    def test_selective_min_section_chars_nonnegative(self) -> None:
        with pytest.raises(ValidationError):
            SelectiveConfig(min_section_chars=-1)
        SelectiveConfig(min_section_chars=0)  # zero allowed (passthrough)

    def test_selective_pending_store_literal_rejects_typo(self) -> None:
        with pytest.raises(ValidationError):
            SelectiveConfig(pending_store="memry")  # type: ignore[arg-type]
        SelectiveConfig(pending_store="memory")
        SelectiveConfig(pending_store="sqlite")

    def test_extraction_rejects_invalid_ranges(self) -> None:
        with pytest.raises(ValidationError):
            ExtractionConfig(max_facts=0)
        with pytest.raises(ValidationError):
            ExtractionConfig(min_response_chars=-1)
        with pytest.raises(ValidationError):
            ExtractionConfig(dedup_threshold=1.5)
        with pytest.raises(ValidationError):
            ExtractionConfig(dedup_threshold=-0.1)
        with pytest.raises(ValidationError):
            ExtractionConfig(max_input_chars=0)

    def test_auto_index_min_chars_nonnegative(self) -> None:
        with pytest.raises(ValidationError):
            AutoIndexConfig(min_chars=-100)
        AutoIndexConfig(min_chars=0)  # zero = index everything

    def test_relevance_scorer_embedding_timeout_positive(self) -> None:
        with pytest.raises(ValidationError):
            RelevanceScorerConfig(embedding_timeout=0.0)
        with pytest.raises(ValidationError):
            RelevanceScorerConfig(embedding_timeout=-1.0)

    def test_reconnect_delay_must_not_exceed_max(self) -> None:
        with pytest.raises(ValidationError):
            UpstreamServerConfig(
                prefix="x", reconnect_delay_seconds=10, max_reconnect_delay_seconds=5
            )

    def test_reconnect_delay_equal_to_max_is_valid(self) -> None:
        cfg = UpstreamServerConfig(
            prefix="x", reconnect_delay_seconds=5, max_reconnect_delay_seconds=5
        )
        assert cfg.reconnect_delay_seconds == 5

    def test_circuit_max_failures_rejects_negative(self) -> None:
        with pytest.raises(ValidationError):
            UpstreamServerConfig(prefix="x", circuit_max_failures=-1)

    def test_circuit_max_failures_zero_is_valid_disabled(self) -> None:
        """0 disables the per-upstream breaker (#608) — must validate."""
        cfg = UpstreamServerConfig(prefix="x", circuit_max_failures=0)
        assert cfg.circuit_max_failures == 0

    def test_circuit_reset_seconds_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            UpstreamServerConfig(prefix="x", circuit_reset_seconds=0)

    def test_circuit_defaults(self) -> None:
        cfg = UpstreamServerConfig(prefix="x")
        assert cfg.circuit_max_failures == 3
        assert cfg.circuit_reset_seconds == 60.0

    def test_hybrid_min_head_must_not_exceed_head(self) -> None:
        """min_head_chars > head_chars makes HybridCompressor's head-budget
        guard fall back to truncation on EVERY call — the operator's chosen
        hybrid strategy silently never runs. Rejected at load instead."""
        with pytest.raises(ValidationError, match="min_head_chars"):
            HybridConfig(head_chars=5000, min_head_chars=9000)

    def test_hybrid_min_head_equal_to_head_is_valid(self) -> None:
        cfg = HybridConfig(head_chars=500, min_head_chars=500)
        assert cfg.min_head_chars == cfg.head_chars

    def test_hybrid_defaults_are_valid(self) -> None:
        cfg = HybridConfig()
        assert cfg.min_head_chars <= cfg.head_chars


class TestUpstreamOrigin:
    """`origin` import-provenance block (#475) — schema documented server-side.

    The proxy runtime never reads `origin`; these pins exist so the shape the
    CLI import paths write keeps validating here (the CLI constructs it via
    this model) and so compat with configs written by newer/older versions
    cannot silently regress.
    """

    _FULL_ORIGIN = {
        "schema_version": 1,
        "source": {"kind": "claude-user", "pruned": False},
        "duplicates": [
            {"kind": "claude-desktop", "pruned": False},
            {"kind": "mcp-json", "path": "/proj/.mcp.json", "pruned": False},
        ],
        "imported_at": "2026-06-11T05:00:00Z",
        "original": {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-github"],
            "env": {"GITHUB_TOKEN": "ghp_x"},
        },
    }

    def test_full_origin_block_validates_on_upstream_entry(self) -> None:
        cfg = UpstreamServerConfig(prefix="gh", command="npx", origin=self._FULL_ORIGIN)
        assert cfg.origin is not None
        assert cfg.origin.source.kind == "claude-user"
        assert cfg.origin.source.pruned is False
        assert [d.kind for d in cfg.origin.duplicates] == ["claude-desktop", "mcp-json"]
        assert cfg.origin.duplicates[1].path == "/proj/.mcp.json"
        # Verbatim original survives validation untouched — it is what
        # `mms eject` restores.
        assert cfg.origin.original == self._FULL_ORIGIN["original"]

    def test_origin_defaults(self) -> None:
        origin = UpstreamOrigin(source=OriginSource(kind="claude-user"))
        assert origin.schema_version == 1
        assert origin.duplicates == []
        assert origin.source.pruned is False
        assert origin.source.pruned_at is None
        assert origin.original is None

    def test_unknown_origin_keys_ignored_for_forward_compat(self) -> None:
        """A config written by a newer CLI (schema_version bump adding keys,
        or a new source kind) must still load in this server — pydantic's
        default ``extra="ignore"`` is the compat mechanism (#475)."""
        block = {
            "schema_version": 2,
            "source": {"kind": "some-future-host", "pruned": False, "new_field": 1},
            "future_top_level": {"x": 1},
        }
        cfg = UpstreamServerConfig(prefix="gh", command="npx", origin=block)
        assert cfg.origin is not None
        assert cfg.origin.schema_version == 2
        assert cfg.origin.source.kind == "some-future-host"

    def test_entry_without_origin_still_valid(self) -> None:
        cfg = UpstreamServerConfig(prefix="gh", command="npx")
        assert cfg.origin is None


class TestSurfacingLtmTransportConfig:
    def test_stdio_transport_keeps_existing_defaults(self) -> None:
        cfg = SurfacingConfig()

        assert cfg.ltm_mcp_transport == "stdio"
        assert cfg.ltm_mcp_command == "memtomem-server"
        assert cfg.ltm_mcp_url == ""
        assert cfg.ltm_mcp_headers is None

    def test_network_transport_requires_url(self) -> None:
        with pytest.raises(ValidationError, match="ltm_mcp_url is required"):
            SurfacingConfig(ltm_mcp_transport="sse")

        with pytest.raises(ValidationError, match="ltm_mcp_url is required"):
            SurfacingConfig(ltm_mcp_transport="streamable_http")

    def test_network_transport_accepts_url_and_headers(self) -> None:
        cfg = SurfacingConfig(
            ltm_mcp_transport="streamable_http",
            ltm_mcp_url="https://ltm.example/mcp",
            ltm_mcp_headers={"Authorization": "Bearer token"},
        )

        assert cfg.ltm_mcp_url == "https://ltm.example/mcp"
        assert cfg.ltm_mcp_headers == {"Authorization": "Bearer token"}


class TestSurfacingTimeoutFinite:
    """``surfacing.timeout_seconds`` must be finite (#1522), as
    ``hook.daemon_timeout_seconds`` is: ``+inf`` is not a long budget but a
    deadline the daemon wire refuses to send and the hook reader drops."""

    @pytest.mark.parametrize(
        ("value", "error_type"),
        [
            (float("inf"), "finite_number"),
            (float("-inf"), "finite_number"),
            (float("nan"), "finite_number"),
        ],
    )
    def test_non_finite_is_rejected(self, value: float, error_type: str) -> None:
        with pytest.raises(ValidationError) as excinfo:
            SurfacingConfig(timeout_seconds=value)

        errors = excinfo.value.errors()
        assert [(e["loc"], e["type"]) for e in errors] == [(("timeout_seconds",), error_type)]

    @pytest.mark.parametrize("raw", ["inf", "infinity", "1.79769313486232e+308"])
    def test_env_spelling_of_infinity_fails_config_construction(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS", raw)

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()

        errors = excinfo.value.errors()
        assert [(e["loc"], e["type"]) for e in errors] == [
            (("surfacing", "timeout_seconds"), "finite_number")
        ]

    @pytest.mark.parametrize("raw", ["1e308", "1.7976931348623157e308"])
    def test_largest_finite_values_are_accepted(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__TIMEOUT_SECONDS", raw)

        assert STMConfig().surfacing.timeout_seconds == float(raw)


_UPSTREAM = {"command": "echo", "prefix": "gh"}

# (model, field, the other fields it needs). ``call_timeout_seconds`` is paired with
# an equal ``overall_deadline_seconds`` so the ordering validator cannot be what
# refuses it.
_PROXY_DEADLINES = [
    (LLMCompressorConfig, "llm_timeout_seconds", {"provider": LLMProvider.OLLAMA}),
    (UpstreamServerConfig, "connect_timeout_seconds", _UPSTREAM),
    (UpstreamServerConfig, "call_timeout_seconds", _UPSTREAM),
    (UpstreamServerConfig, "overall_deadline_seconds", _UPSTREAM),
    (ToolgraphConfig, "timeout_seconds", {}),
    (ProxyConfig, "lock_timeout_seconds", {}),
    (RelevanceScorerConfig, "embedding_timeout", {}),
]


def _deadline_kwargs(field: str, value: float) -> dict[str, float]:
    if field == "call_timeout_seconds":
        return {field: value, "overall_deadline_seconds": value}
    return {field: value}


class TestProxyDeadlinesFinite:
    """The proxy's deadline fields must be finite (#1560), as
    ``surfacing.timeout_seconds`` is (#1522): ``gt=0.0`` alone admits ``+inf``."""

    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
    @pytest.mark.parametrize(
        ("model", "field", "extra"),
        _PROXY_DEADLINES,
        ids=[f"{m.__name__}.{f}" for m, f, _ in _PROXY_DEADLINES],
    )
    def test_non_finite_is_rejected(
        self, model: type, field: str, extra: dict[str, object], value: float
    ) -> None:
        kwargs = _deadline_kwargs(field, value)
        with pytest.raises(ValidationError) as excinfo:
            model(**extra, **kwargs)

        errors = excinfo.value.errors()
        assert [(e["loc"], e["type"]) for e in errors] == [
            ((name,), "finite_number") for name in kwargs
        ]

    @pytest.mark.parametrize(
        ("model", "field", "extra"),
        _PROXY_DEADLINES,
        ids=[f"{m.__name__}.{f}" for m, f, _ in _PROXY_DEADLINES],
    )
    def test_largest_finite_value_is_accepted(
        self, model: type, field: str, extra: dict[str, object]
    ) -> None:
        largest = 1.7976931348623157e308

        built = model(**extra, **_deadline_kwargs(field, largest))

        assert getattr(built, field) == largest

    @pytest.mark.parametrize("raw", ["inf", "infinity"])
    def test_env_spelling_of_infinity_fails_config_construction(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__LOCK_TIMEOUT_SECONDS", raw)

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()

        errors = excinfo.value.errors()
        assert [(e["loc"], e["type"]) for e in errors] == [
            (("proxy", "lock_timeout_seconds"), "finite_number")
        ]

    def test_file_upstream_with_infinite_deadline_is_not_completed_from_env(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An env override of a file upstream is completed from the file only
        when the file entry with the env fields on top validates. With an
        ``Infinity`` deadline in the file and only ``COMMAND`` overridden it does
        not, so the env entry stands alone and lacks ``prefix``; a positive,
        finite env override of that deadline as well makes the combination
        validate, and ``0`` (finite but invalid) does not."""
        cfg_file = tmp_path / "stm_proxy.json"
        cfg_file.write_text(
            '{"enabled": true, "upstream_servers": {"gh": {"prefix": "gh", '
            '"command": "echo", "connect_timeout_seconds": Infinity}}}',
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(cfg_file))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "cat")

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()
        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            (("proxy", "upstream_servers", "gh", "prefix"), "missing")
        ]

        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__CONNECT_TIMEOUT_SECONDS", "0")
        with pytest.raises(ValidationError) as excinfo:
            STMConfig()
        assert sorted((e["loc"], e["type"]) for e in excinfo.value.errors()) == [
            (("proxy", "upstream_servers", "gh", "connect_timeout_seconds"), "greater_than"),
            (("proxy", "upstream_servers", "gh", "prefix"), "missing"),
        ]

        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__CONNECT_TIMEOUT_SECONDS", "47"
        )
        server = STMConfig().proxy.upstream_servers["gh"]
        assert (server.prefix, server.command, server.connect_timeout_seconds) == (
            "gh",
            "cat",
            47.0,
        )

        monkeypatch.delenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND")
        monkeypatch.delenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__CONNECT_TIMEOUT_SECONDS")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__PREFIX", "gh2")
        server = STMConfig().proxy.upstream_servers["gh"]
        assert (server.prefix, server.command, server.connect_timeout_seconds) == (
            "gh2",
            "",
            30.0,
        )


_LARGEST_FINITE = 1.7976931348623157e308

# (model, field, the other fields it needs). Each reconnect delay has a finite
# partner. For ``reconnect_delay_seconds=inf`` the ``<=`` ordering check could also
# object (no finite cap is above it); the exact ``finite_number`` assertion is what
# tells the field's own error from an ordering ``value_error``.
_RETRY_AND_CIRCUIT_FIELDS = [
    (
        UpstreamServerConfig,
        "reconnect_delay_seconds",
        {**_UPSTREAM, "max_reconnect_delay_seconds": _LARGEST_FINITE},
    ),
    (
        UpstreamServerConfig,
        "max_reconnect_delay_seconds",
        {**_UPSTREAM, "reconnect_delay_seconds": 0.0},
    ),
    (UpstreamServerConfig, "circuit_reset_seconds", _UPSTREAM),
    (SurfacingConfig, "circuit_reset_seconds", {}),
]


class TestRetryAndCircuitDurationsFinite:
    """``inf`` in a reconnect delay only makes a retry wait out the call's deadline,
    and in a ``circuit_reset_seconds`` it keeps a tripped breaker from ever probing
    again on its own; these fields must be finite (#1602)."""

    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
    @pytest.mark.parametrize(
        ("model", "field", "extra"),
        _RETRY_AND_CIRCUIT_FIELDS,
        ids=[f"{m.__name__}.{f}" for m, f, _ in _RETRY_AND_CIRCUIT_FIELDS],
    )
    def test_non_finite_is_rejected(
        self, model: type, field: str, extra: dict[str, object], value: float
    ) -> None:
        with pytest.raises(ValidationError) as excinfo:
            model(**{**extra, field: value})

        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            ((field,), "finite_number")
        ]

    def test_both_reconnect_delays_infinite_report_both(self) -> None:
        """Accepted before #1602: ``inf <= inf`` passed the ordering validator."""
        with pytest.raises(ValidationError) as excinfo:
            UpstreamServerConfig(
                **_UPSTREAM,
                reconnect_delay_seconds=float("inf"),
                max_reconnect_delay_seconds=float("inf"),
            )

        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            (("reconnect_delay_seconds",), "finite_number"),
            (("max_reconnect_delay_seconds",), "finite_number"),
        ]

    @pytest.mark.parametrize(
        ("model", "field", "extra"),
        _RETRY_AND_CIRCUIT_FIELDS,
        ids=[f"{m.__name__}.{f}" for m, f, _ in _RETRY_AND_CIRCUIT_FIELDS],
    )
    def test_largest_finite_value_is_accepted(
        self, model: type, field: str, extra: dict[str, object]
    ) -> None:
        built = model(**{**extra, field: _LARGEST_FINITE})

        assert getattr(built, field) == _LARGEST_FINITE

    @pytest.mark.parametrize("raw", ["inf", "infinity"])
    def test_env_spelling_of_infinity_fails_config_construction(
        self, raw: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__CIRCUIT_RESET_SECONDS", raw)

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()

        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            (("surfacing", "circuit_reset_seconds"), "finite_number")
        ]

    @pytest.mark.parametrize(
        "fields",
        [
            ["max_reconnect_delay_seconds"],
            ["reconnect_delay_seconds", "max_reconnect_delay_seconds"],
        ],
        ids=["cap-only", "both-delays"],
    )
    def test_env_upstream_with_infinite_delay_fails_config_construction(
        self, fields: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both were accepted before #1602 (``inf <= inf`` for the pair)."""
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__PREFIX", "gh")
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "echo")
        for field in fields:
            monkeypatch.setenv(f"MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__{field.upper()}", "inf")

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()

        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            (("proxy", "upstream_servers", "gh", field), "finite_number") for field in fields
        ]

    def test_file_upstream_with_infinite_circuit_reset_is_not_completed_from_env(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With ``Infinity`` in the file and only ``COMMAND`` overridden, the
        merged entry does not validate, so the env entry stands alone and lacks
        ``prefix``; a finite env override of the same field completes it."""
        cfg_file = tmp_path / "stm_proxy.json"
        cfg_file.write_text(
            '{"enabled": true, "upstream_servers": {"gh": {"prefix": "gh", '
            '"command": "echo", "circuit_reset_seconds": Infinity}}}',
            encoding="utf-8",
        )
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__CONFIG_PATH", str(cfg_file))
        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__COMMAND", "cat")

        with pytest.raises(ValidationError) as excinfo:
            STMConfig()
        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            (("proxy", "upstream_servers", "gh", "prefix"), "missing")
        ]

        monkeypatch.setenv("MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__GH__CIRCUIT_RESET_SECONDS", "45")
        server = STMConfig().proxy.upstream_servers["gh"]
        assert (server.prefix, server.command, server.circuit_reset_seconds) == (
            "gh",
            "cat",
            45.0,
        )


class TestSurfacingNoAgeLimitDurations:
    """``inf`` stays valid where it means "no age limit" (#1602): the cooldown
    window, the result-cache TTL and the cross-session dedup TTL. ``nan`` and
    ``-inf`` are still refused."""

    _FIELDS = ["cooldown_seconds", "cache_ttl_seconds", "dedup_ttl_seconds"]

    @pytest.mark.parametrize("field", _FIELDS)
    def test_inf_is_accepted(self, field: str) -> None:
        assert getattr(SurfacingConfig(**{field: float("inf")}), field) == float("inf")

    @pytest.mark.parametrize("field", _FIELDS)
    def test_env_spelling_of_infinity_is_accepted(
        self, field: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(f"MEMTOMEM_STM_SURFACING__{field.upper()}", "inf")

        assert getattr(STMConfig().surfacing, field) == float("inf")

    @pytest.mark.parametrize("value", [float("-inf"), float("nan")])
    @pytest.mark.parametrize("field", _FIELDS)
    def test_negative_infinity_and_nan_are_rejected(self, field: str, value: float) -> None:
        with pytest.raises(ValidationError) as excinfo:
            SurfacingConfig(**{field: value})

        assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
            ((field,), "greater_than_equal")
        ]


class TestSurfacingMinScoreDefault:
    """#875 — the default ``min_score`` is drawn on the baseline RRF scale.

    Core fuses with ``sum(w / (k + rank))`` (``search/fusion.py``) over two
    equally weighted legs of at most ``C`` candidates, ``k=60``, ``C=50``.
    The default must sit strictly above the best single-leg score and at or
    below the worst two-leg score, so "found by both legs" is the boundary
    it encodes.
    """

    RRF_K = 60
    CANDIDATES = 50

    def test_default_sits_on_the_rrf_two_leg_boundary(self) -> None:
        best_single_leg = 1 / (self.RRF_K + 1)
        worst_two_leg = 2 / (self.RRF_K + self.CANDIDATES)
        default = SurfacingConfig().min_score

        assert best_single_leg < default <= worst_two_leg, (
            f"min_score={default} must lie in ({best_single_leg}, {worst_two_leg}] "
            "so a memory both retrieval legs found survives at any rank and a "
            "single-leg hit does not"
        )

    def test_default_admits_the_deepest_two_leg_agreement(self) -> None:
        """The worst case a two-leg agreement can produce still passes."""
        deepest_agreement = 1 / (self.RRF_K + self.CANDIDATES) * 2
        assert deepest_agreement >= SurfacingConfig().min_score

    def test_default_rejects_the_best_single_leg_hit(self) -> None:
        """Rank 1 in one leg and absent from the other does not pass."""
        best_single_leg = 1 / (self.RRF_K + 1)
        assert best_single_leg < SurfacingConfig().min_score

    def test_auto_tune_bounds_still_bracket_the_default(self) -> None:
        cfg = SurfacingConfig()
        assert cfg.auto_tune_score_floor <= cfg.min_score <= cfg.auto_tune_score_ceiling


class TestSurfacingWarmupConfig:
    """#664 PR 2: background LTM warm-up defaults on and is env-toggleable
    (surfacing config is env-only — there is no surfacing JSON section)."""

    def test_warmup_enabled_defaults_true(self) -> None:
        assert SurfacingConfig().warmup_enabled is True

    def test_warmup_enabled_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__WARMUP_ENABLED", "false")
        assert STMConfig().surfacing.warmup_enabled is False

    def test_shared_daemon_route_is_explicit_opt_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert SurfacingConfig().use_daemon is False
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__USE_DAEMON", "true")
        assert STMConfig().surfacing.use_daemon is True


class TestSurfacingNamespaceScopeConfig:
    """Namespace exclusion and cwd project scoping: defaults and env overrides."""

    def test_defaults(self) -> None:
        cfg = SurfacingConfig()
        assert cfg.exclude_namespaces == ["claude-plans", "codex"]
        assert cfg.project_scope_from_cwd is True

    def test_default_list_is_not_shared_between_instances(self) -> None:
        first = SurfacingConfig()
        first.exclude_namespaces.append("mutated")
        assert SurfacingConfig().exclude_namespaces == ["claude-plans", "codex"]

    def test_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__EXCLUDE_NAMESPACES", "[]")
        monkeypatch.setenv("MEMTOMEM_STM_SURFACING__PROJECT_SCOPE_FROM_CWD", "false")
        surfacing = STMConfig().surfacing
        assert surfacing.exclude_namespaces == []
        assert surfacing.project_scope_from_cwd is False


class TestLLMCompressorApiKey:
    """``provider=openai|anthropic`` with empty ``api_key`` used to send a
    malformed ``Bearer `` header and silently fall back to truncate; validate
    at config-load time instead so misconfiguration is loud."""

    def test_openai_empty_api_key_rejected_when_env_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
            LLMCompressorConfig(provider=LLMProvider.OPENAI)

    def test_anthropic_empty_api_key_rejected_when_env_missing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError, match="ANTHROPIC_API_KEY"):
            LLMCompressorConfig(provider=LLMProvider.ANTHROPIC)

    def test_openai_env_fallback_populates_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
        cfg = LLMCompressorConfig(provider=LLMProvider.OPENAI)
        assert cfg.api_key == "sk-from-env"

    def test_anthropic_env_fallback_populates_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "ant-from-env")
        cfg = LLMCompressorConfig(provider=LLMProvider.ANTHROPIC)
        assert cfg.api_key == "ant-from-env"

    def test_explicit_api_key_bypasses_env_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        cfg = LLMCompressorConfig(provider=LLMProvider.OPENAI, api_key="sk-explicit")
        assert cfg.api_key == "sk-explicit"

    def test_ollama_does_not_require_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cfg = LLMCompressorConfig(provider=LLMProvider.OLLAMA)
        assert cfg.api_key == ""

    def test_whitespace_only_env_treated_as_missing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "   ")
        with pytest.raises(ValidationError, match="OPENAI_API_KEY"):
            LLMCompressorConfig(provider=LLMProvider.OPENAI)


class TestLLMExternalDestination:
    """``LLMCompressorConfig.is_external_destination`` — powers the #610
    scan-off startup warning. OpenAI/Anthropic always leave the machine; Ollama
    only when its ``base_url`` host is non-loopback."""

    def test_openai_is_external(self) -> None:
        cfg = LLMCompressorConfig(provider=LLMProvider.OPENAI, api_key="sk-x")
        assert cfg.is_external_destination() is True

    def test_anthropic_is_external(self) -> None:
        cfg = LLMCompressorConfig(provider=LLMProvider.ANTHROPIC, api_key="ant-x")
        assert cfg.is_external_destination() is True

    def test_ollama_localhost_is_local(self) -> None:
        cfg = LLMCompressorConfig(
            provider=LLMProvider.OLLAMA, base_url="http://localhost:11434"
        )
        assert cfg.is_external_destination() is False

    def test_ollama_loopback_ip_is_local(self) -> None:
        cfg = LLMCompressorConfig(
            provider=LLMProvider.OLLAMA, base_url="http://127.0.0.1:11434"
        )
        assert cfg.is_external_destination() is False

    def test_ollama_empty_base_url_is_local(self) -> None:
        cfg = LLMCompressorConfig(provider=LLMProvider.OLLAMA, base_url="")
        assert cfg.is_external_destination() is False

    def test_ollama_remote_host_is_external(self) -> None:
        cfg = LLMCompressorConfig(
            provider=LLMProvider.OLLAMA, base_url="http://192.168.1.5:11434"
        )
        assert cfg.is_external_destination() is True


class TestSurfacingNumericConstraints:
    def test_surfacing_min_score_range(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(min_score=-0.01)
        with pytest.raises(ValidationError):
            SurfacingConfig(min_score=1.5)

    def test_surfacing_timeouts_positive(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(timeout_seconds=0.0)
        with pytest.raises(ValidationError):
            SurfacingConfig(timeout_seconds=-1.0)
        with pytest.raises(ValidationError):
            SurfacingConfig(circuit_reset_seconds=0.0)

    def test_surfacing_cooldown_nonnegative(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(cooldown_seconds=-1.0)
        SurfacingConfig(cooldown_seconds=0.0)  # 0 disables cooldown

    def test_surfacing_auto_tune_increment_positive(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(auto_tune_score_increment=0.0)
        with pytest.raises(ValidationError):
            SurfacingConfig(auto_tune_score_increment=-0.01)

    def test_surfacing_counts_positive(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(max_results=0)
        with pytest.raises(ValidationError):
            SurfacingConfig(max_surfacings_per_minute=0)
        with pytest.raises(ValidationError):
            SurfacingConfig(max_injection_chars=0)
        with pytest.raises(ValidationError):
            SurfacingConfig(min_query_tokens=0)
        with pytest.raises(ValidationError):
            SurfacingConfig(feedback_demotion_negative_threshold=0)

    def test_surfacing_context_window_nonnegative(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(context_window_size=-1)
        SurfacingConfig(context_window_size=0)  # 0 disables

    def test_surfacing_injection_mode_literal(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(injection_mode="postpend")  # type: ignore[arg-type]
        for mode in ("prepend", "append", "section"):
            SurfacingConfig(injection_mode=mode)  # type: ignore[arg-type]

    def test_surfacing_injection_mode_default_is_append(self) -> None:
        """#348: default is ``append`` so the progressive-delivery path
        surfaces by default. ``prepend`` short-circuits in progressive mode
        because it would shift ``stm_proxy_read_more`` character offsets."""
        assert SurfacingConfig().injection_mode == "append"

    def test_surfacing_result_format_literal(self) -> None:
        with pytest.raises(ValidationError):
            SurfacingConfig(result_format="json")  # type: ignore[arg-type]
        SurfacingConfig(result_format="compact")
        SurfacingConfig(result_format="structured")

    def test_surfacing_result_format_default_is_structured(self) -> None:
        """#560: compact's 2-decimal score rendering collapses the RRF
        score distribution to a single value above ``min_score``, blinding
        the filter and the auto-tuner. ``structured`` carries full-precision
        scores (and real chunk ids) and auto-downgrades to compact for
        cores that don't advertise it."""
        assert SurfacingConfig().result_format == "structured"


class TestLangfuseInterdepValidator:
    def test_enabled_requires_both_keys(self) -> None:
        with pytest.raises(ValidationError, match="public_key and secret_key"):
            LangfuseConfig(enabled=True)
        with pytest.raises(ValidationError, match="public_key and secret_key"):
            LangfuseConfig(enabled=True, public_key="pk-lf-x")
        with pytest.raises(ValidationError, match="public_key and secret_key"):
            LangfuseConfig(enabled=True, secret_key="sk-lf-x")

    def test_enabled_with_both_keys_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Stub out the package-availability validator — that axis is covered
        # separately by ``TestLangfusePackageValidator``.
        import importlib.util as importlib_util

        real_find_spec = importlib_util.find_spec

        def _fake_find_spec(name: str, package: str | None = None) -> object | None:
            return object() if name == "langfuse" else real_find_spec(name, package)

        monkeypatch.setattr("importlib.util.find_spec", _fake_find_spec)
        cfg = LangfuseConfig(enabled=True, public_key="pk-lf-x", secret_key="sk-lf-x")
        assert cfg.enabled is True

    def test_disabled_allows_empty_keys(self) -> None:
        cfg = LangfuseConfig(enabled=False)
        assert cfg.public_key == ""


class TestLangfusePackageValidator:
    """``LangfuseConfig.enabled=true`` must fail-fast when the langfuse extra is absent."""

    def test_enabled_without_langfuse_package_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import importlib.util as importlib_util

        def _fake_find_spec(name: str, package: str | None = None) -> object | None:
            return None if name == "langfuse" else importlib_util.find_spec(name, package)

        monkeypatch.setattr("importlib.util.find_spec", _fake_find_spec)
        with pytest.raises(ValidationError, match="'langfuse' package is not installed"):
            LangfuseConfig(enabled=True, public_key="pk-lf-x", secret_key="sk-lf-x")

    def test_enabled_with_langfuse_package_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The validator only probes ``find_spec``; any non-None stand-in is
        # sufficient. We patch rather than relying on the dev env because
        # the langfuse extra is not included in ``uv sync`` by default.
        import importlib.util as importlib_util

        real_find_spec = importlib_util.find_spec

        def _fake_find_spec(name: str, package: str | None = None) -> object | None:
            return object() if name == "langfuse" else real_find_spec(name, package)

        monkeypatch.setattr("importlib.util.find_spec", _fake_find_spec)
        cfg = LangfuseConfig(enabled=True, public_key="pk-lf-x", secret_key="sk-lf-x")
        assert cfg.enabled is True

    def test_disabled_skips_package_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []

        def _tracking_find_spec(name: str, package: str | None = None) -> object | None:
            calls.append(name)
            return None

        monkeypatch.setattr("importlib.util.find_spec", _tracking_find_spec)
        cfg = LangfuseConfig(enabled=False)
        assert cfg.enabled is False
        assert "langfuse" not in calls


class TestOtlpPackageValidator:
    """``OtlpExportConfig.enabled=true`` must refuse an install that ``init_otlp`` would crash on.

    Lives here rather than in ``tests/test_observability_otlp.py`` because that
    module imports the OpenTelemetry SDK at collection time; these stubs make
    the result independent of which extras the test environment has.
    """

    _OTEL_MODULES = ("opentelemetry.sdk", "opentelemetry.exporter.otlp.proto.http")

    def _stub(self, monkeypatch: pytest.MonkeyPatch, absent: set[str]) -> None:
        # The header-env validator runs on the same model; clear its inputs so
        # it cannot raise first and stand in for the error under test.
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_HEADERS", raising=False)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_HEADERS", raising=False)
        import importlib.util as importlib_util

        real_find_spec = importlib_util.find_spec

        def _fake_find_spec(name: str, package: str | None = None) -> object | None:
            if name in absent:
                return None
            if name in self._OTEL_MODULES or name == "requests":
                return object()
            return real_find_spec(name, package)

        monkeypatch.setattr("importlib.util.find_spec", _fake_find_spec)

    def test_enabled_without_requests_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # ``_export_session`` imports requests; a validator that probed only
        # the SDK and the exporter passed this install and setup then crashed.
        self._stub(monkeypatch, absent={"requests"})
        with pytest.raises(ValidationError, match=r"missing: requests\)"):
            OtlpExportConfig(enabled=True, endpoint="http://localhost:4318")

    def test_enabled_with_every_module_found_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._stub(monkeypatch, absent=set())
        cfg = OtlpExportConfig(enabled=True, endpoint="http://localhost:4318")
        assert cfg.enabled is True


class TestProxyConfigUniquePrefixes:
    """Two upstreams sharing a prefix used to load fine and silently drop the
    second upstream's colliding tools at ``ProxyManager.start()``. Reject at
    config-load time so the typo surfaces immediately."""

    def test_duplicate_prefix_two_upstreams_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # LLMCompressorConfig has its own env-driven validator; isolate.
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "serverA": UpstreamServerConfig(prefix="mcp1", command="a"),
                    "serverB": UpstreamServerConfig(prefix="mcp1", command="b"),
                }
            )
        msg = str(exc_info.value)
        # Both upstream keys AND the colliding prefix value must appear so the
        # user can locate the typo without re-reading the config.
        assert "mcp1" in msg
        assert "serverA" in msg
        assert "serverB" in msg

    def test_three_way_collision_lists_all_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "a": UpstreamServerConfig(prefix="dup", command="x"),
                    "b": UpstreamServerConfig(prefix="dup", command="y"),
                    "c": UpstreamServerConfig(prefix="dup", command="z"),
                }
            )
        msg = str(exc_info.value)
        # All three upstream keys reported in one error so the user fixes
        # them in a single round-trip rather than chasing them one at a time.
        for key in ("a", "b", "c"):
            assert f"'{key}'" in msg

    def test_unique_prefixes_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cfg = ProxyConfig(
            upstream_servers={
                "gh": UpstreamServerConfig(prefix="gh", command="gh-server"),
                "fs": UpstreamServerConfig(prefix="fs", command="fs-server"),
                "slack": UpstreamServerConfig(prefix="slack", command="slack-server"),
            }
        )
        assert set(cfg.upstream_servers) == {"gh", "fs", "slack"}

    def test_single_upstream_passes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cfg = ProxyConfig(
            upstream_servers={"only": UpstreamServerConfig(prefix="only", command="x")}
        )
        assert cfg.upstream_servers["only"].prefix == "only"

    def test_two_collision_groups_reported_together(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "a1": UpstreamServerConfig(prefix="alpha", command="x"),
                    "a2": UpstreamServerConfig(prefix="alpha", command="y"),
                    "b1": UpstreamServerConfig(prefix="beta", command="x"),
                    "b2": UpstreamServerConfig(prefix="beta", command="y"),
                }
            )
        msg = str(exc_info.value)
        # Independent collision groups must surface together so the user
        # doesn't need a second load to find the second typo.
        assert "alpha" in msg
        assert "beta" in msg


class TestProxyConfigNonemptyPrefix:
    """``UpstreamServerConfig.prefix`` is required but had no min-length, so
    an empty string used to validate fine and produce composed names like
    ``__list_items``. A single empty prefix also slipped past the
    uniqueness check (#265). Reject at config-load with the upstream key
    named so the user can locate the typo."""

    def test_empty_prefix_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "blank": UpstreamServerConfig(prefix="", command="x"),
                }
            )
        msg = str(exc_info.value)
        assert "blank" in msg
        assert "Empty upstream prefix" in msg

    def test_whitespace_only_prefix_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Whitespace-only is the same typo class as empty — fail it the same way.
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "spaces": UpstreamServerConfig(prefix="   ", command="x"),
                }
            )
        assert "spaces" in str(exc_info.value)

    def test_multiple_empty_prefixes_listed_together(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "a": UpstreamServerConfig(prefix="", command="x"),
                    "b": UpstreamServerConfig(prefix="", command="y"),
                    "ok": UpstreamServerConfig(prefix="real", command="z"),
                }
            )
        msg = str(exc_info.value)
        # Both offenders surface in one error so the user fixes them both
        # before the uniqueness validator (which would otherwise also fire
        # on the empty/empty pair) becomes the second-iteration noise.
        assert "'a'" in msg
        assert "'b'" in msg
        # The legitimate upstream is not falsely flagged.
        assert "'ok'" not in msg

    def test_two_empty_prefixes_report_empty_not_duplicate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Pins validator declaration order: _check_nonempty_upstream_prefixes
        # must run before _check_unique_upstream_prefixes. If the order
        # flipped (e.g. an alphabetical reorder, or a refactor that merges
        # the two), the user would see "Duplicate upstream prefixes
        # detected: prefix '' used by …" — technically true but the empty
        # error is the more actionable root cause.
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(ValidationError) as exc_info:
            ProxyConfig(
                upstream_servers={
                    "a": UpstreamServerConfig(prefix="", command="x"),
                    "b": UpstreamServerConfig(prefix="", command="y"),
                }
            )
        msg = str(exc_info.value)
        assert "Empty upstream prefix" in msg
        assert "Duplicate" not in msg


class TestLogLevel:
    def test_default_is_warning(self) -> None:
        cfg = STMConfig()
        assert cfg.log_level == "WARNING"

    def test_valid_levels_accepted(self) -> None:
        for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            cfg = STMConfig(log_level=level)
            assert cfg.log_level == level

    def test_invalid_level_rejected(self) -> None:
        with pytest.raises(ValidationError):
            STMConfig(log_level="TRACE")  # type: ignore[arg-type]

    def test_env_var_overrides_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_LOG_LEVEL", "DEBUG")
        cfg = STMConfig()
        assert cfg.log_level == "DEBUG"


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("localhost", True),
        ("127.0.0.0", True),
        ("127.255.255.255", True),
        ("126.255.255.255", False),
        ("128.0.0.1", False),
        ("::1", True),
        ("0:0:0:0:0:0:0:1", True),
        ("::2", False),
        ("fe80::1", False),
        ("0.0.0.0", False),
        ("::", False),
        ("", False),
    ],
)
def test_is_loopback_host_boundaries(host: str, expected: bool) -> None:
    """Pin the daemon's loopback trust boundary for IPv4 and IPv6."""
    assert _is_loopback_host(host) is expected


class TestDaemonHostConstraint:
    """The surfacing daemon is token-authenticated and local-only; a
    non-loopback ``host`` is rejected unless explicitly opted into."""

    def test_default_is_loopback(self) -> None:
        assert DaemonConfig().host == "127.0.0.1"

    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "127.0.0.2", "::1"])
    def test_loopback_forms_accepted(self, host: str) -> None:
        # Whole 127.0.0.0/8 + ::1 + the literal localhost — not a 3-string allowlist.
        assert DaemonConfig(host=host).host == host

    @pytest.mark.parametrize("host", ["0.0.0.0", "", "10.0.0.5", "::", "evil.example.com"])
    def test_non_loopback_rejected_without_optin(self, host: str) -> None:
        # ``""`` and ``0.0.0.0`` both bind every interface; arbitrary hostnames
        # and routable IPs are non-loopback. All fail closed.
        with pytest.raises(ValidationError):
            DaemonConfig(host=host)

    def test_non_loopback_allowed_with_optin(self) -> None:
        cfg = DaemonConfig(host="0.0.0.0", allow_non_loopback=True)
        assert cfg.host == "0.0.0.0"

    def test_rejected_via_stmconfig_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_DAEMON__HOST", "0.0.0.0")
        with pytest.raises(ValidationError):
            STMConfig()

    def test_allowed_via_stmconfig_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_DAEMON__HOST", "0.0.0.0")
        monkeypatch.setenv("MEMTOMEM_STM_DAEMON__ALLOW_NON_LOOPBACK", "true")
        assert STMConfig().daemon.host == "0.0.0.0"


class TestDaemonConcurrencyConstraint:
    """``max_concurrent_ltm_ops`` bounds how many admitted requests hold the
    LTM session at once (#874). Both ends of the range are load-bearing: ``1``
    is the documented escape hatch back to the serialized daemon, and the upper
    bound keeps a burst from fanning out past what the LTM child can serve."""

    def test_default_allows_a_burst_to_overlap(self) -> None:
        assert DaemonConfig().max_concurrent_ltm_ops == 4

    def test_one_is_accepted_as_the_serialized_escape_hatch(self) -> None:
        assert DaemonConfig(max_concurrent_ltm_ops=1).max_concurrent_ltm_ops == 1

    @pytest.mark.parametrize("value", [0, -1, 17])
    def test_out_of_range_rejected(self, value: int) -> None:
        # Zero would admit requests into a queue nothing ever drains.
        with pytest.raises(ValidationError):
            DaemonConfig(max_concurrent_ltm_ops=value)

    def test_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MEMTOMEM_STM_DAEMON__MAX_CONCURRENT_LTM_OPS", "2")
        assert STMConfig().daemon.max_concurrent_ltm_ops == 2


class TestHookDeadlineBudgetConstraint:
    """``daemon_timeout_seconds`` becomes the client deadline
    (``now + budget``), so a non-finite value is not a big budget — it is a
    deadline the daemon can never enforce. ``+inf`` passed ``gt=0.0`` and
    produced an infinite deadline the daemon now rejects as unusable (#722),
    which would silently disable surfacing for an accepted configuration;
    ``NaN`` already failed ``gt`` but is pinned here so the rejection is a
    contract, not a comparison accident."""

    @pytest.mark.parametrize("bad", [float("inf"), float("nan")])
    def test_non_finite_budget_rejected(self, bad: float) -> None:
        with pytest.raises(ValidationError):
            HookConfig(daemon_timeout_seconds=bad)

    def test_ordinary_budget_accepted(self) -> None:
        assert HookConfig(daemon_timeout_seconds=2.5).daemon_timeout_seconds == 2.5


@pytest.mark.parametrize("raw", ["full", "compact"])
def test_block_style_is_read_from_the_environment(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__BLOCK_STYLE", raw)

    assert STMConfig().surfacing.block_style == raw


def test_an_unknown_block_style_fails_config_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMTOMEM_STM_SURFACING__BLOCK_STYLE", "dense")

    with pytest.raises(ValidationError) as excinfo:
        STMConfig()

    assert [(e["loc"], e["type"]) for e in excinfo.value.errors()] == [
        (("surfacing", "block_style"), "literal_error")
    ]

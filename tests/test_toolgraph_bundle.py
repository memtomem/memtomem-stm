"""Portable Toolgraph bundle parsing and gateway enforcement tests."""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import subprocess
import sys
import threading
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from jsonschema import Draft202012Validator
from mcp.server.mcpserver.exceptions import ToolError

from memtomem_stm.proxy.config import (
    CompressionStrategy,
    ExposureConfig,
    ExposureProfile,
    ProxyConfig,
    ToolgraphConfig,
    UpstreamServerConfig,
)
from memtomem_stm.proxy.manager import ProxyManager, ToolgraphStartupError, UpstreamConnection
from memtomem_stm.proxy.metrics import TokenTracker
from memtomem_stm.proxy.tool_eligibility import (
    REASON_TOOLGRAPH_DRIFTED,
    REASON_TOOLGRAPH_PROTOCOL_ERROR,
    REASON_TOOLGRAPH_UNMAPPED,
)
from memtomem_stm.proxy import toolgraph_bundle as toolgraph_bundle_mod
from memtomem_stm.proxy import config as proxy_config_mod
from memtomem_stm.proxy.toolgraph_bundle import (
    PolicyBundleError,
    bundle_provenance_warnings,
    canonical_json_bytes,
    parse_policy_bundle,
    tool_contract_digest,
)
from memtomem_stm.cli.proxy import cli
from memtomem_stm.cli import proxy as proxy_cli
from memtomem_stm.utils.display import _disp
from memtomem_stm.proxy import manager as manager_mod
from helpers import count_loader_reads

import logging


def _tool(name: str = "read", *, description: str = "Read data") -> SimpleNamespace:
    return SimpleNamespace(
        name=name,
        description=description,
        input_schema={"type": "object"},
        annotations=SimpleNamespace(
            read_only_hint=True,
            destructive_hint=None,
            idempotent_hint=None,
            open_world_hint=None,
        ),
    )


def _bundle(tool: SimpleNamespace, *, profile: str = "strict", decision: str = "eligible"):
    digest = tool_contract_digest(
        server="graph-srv",
        name=tool.name,
        description=tool.description,
        input_schema=tool.input_schema,
        annotations=tool.annotations,
    )
    row = {
        "tool_key": f"graph-srv::{tool.name}",
        "tool_contract_digest": digest,
        "decision": decision,
        "risk_score": 0.8,
    }
    if decision == "rejected":
        row["reason"] = "DENY_VIOLATION"
    return {
        "schema_version": 1,
        "kind": "toolgraph.policy-bundle",
        "created_at": "2026-07-14T00:00:00+00:00",
        "graph_state": {"instance_id": "graph-1", "generation": 7},
        "agent": "stm-proxy",
        "agent_found": True,
        "profile": profile,
        "governance_digest": "a" * 64,
        "catalog_digest": "b" * 64,
        "tools": [row],
    }


def _schema_errors(doc: dict) -> list:
    schema = json.loads(
        files("memtomem_stm.data").joinpath("policy-bundle.schema.json").read_text(encoding="utf-8")
    )
    return list(Draft202012Validator(schema).iter_errors(doc))


def _schema_rejects(doc: dict, *, validator: str, at: list, names: str) -> bool:
    """True when the schema rejects ``doc`` for exactly the intended reason.

    Pinning the keyword, the location, AND the field named in the message keeps a
    conformance assertion from passing on some unrelated error that happens to
    share a validator keyword.
    """
    return any(
        error.validator == validator and list(error.absolute_path) == at and names in error.message
        for error in _schema_errors(doc)
    )


def _parse(doc: dict, *, profile: str = "strict"):
    return parse_policy_bundle(
        canonical_json_bytes(doc), expected_agent="stm-proxy", expected_profile=profile
    )


def _write_bundle(path: Path, doc: dict) -> None:
    temporary = path.with_suffix(".next")
    temporary.write_bytes(canonical_json_bytes(doc))
    temporary.replace(path)


def _manager(tmp_path: Path, *, profile: ExposureProfile = ExposureProfile.STRICT):
    bundle_path = tmp_path / "policy-bundle.json"
    upstream = UpstreamServerConfig(prefix="srv", compression=CompressionStrategy.NONE)
    config = ProxyConfig(
        config_path=tmp_path / "proxy.json",
        upstream_servers={"srv": upstream},
        exposure=ExposureConfig(profile=profile),
        toolgraph=ToolgraphConfig(
            enabled=True,
            source="bundle",
            bundle_path=bundle_path,
            agent_id="stm-proxy",
            query_profile=profile.value,
            server_name_map={"srv": "graph-srv"},
        ),
    )
    manager = ProxyManager(config, TokenTracker())
    live_tool = _tool()
    session = AsyncMock()
    manager._connections["srv"] = UpstreamConnection(
        name="srv", config=upstream, session=session, tools=[live_tool]
    )
    return manager, bundle_path, live_tool


def test_scale_zero_records_no_bundle_penalty(tmp_path: Path):
    """``risk_penalty_scale: 0`` turns demotion off, so the map must stay empty.

    A stored ``0.0`` changes no score, but ``risk_penalty_count`` would then
    report demotions in the exact configuration that disabled them. The stdio
    consult already filtered these; the bundle path did not.
    """
    manager, bundle_path, live_tool = _manager(tmp_path)
    manager._config.toolgraph.risk_penalty_scale = 0.0
    bundle_path.write_text(json.dumps(_bundle(live_tool)), encoding="utf-8")
    manager._refresh_toolgraph_bundle(startup=True)
    assert manager._toolgraph_risk_penalties == {}
    assert manager.get_toolgraph_status()["risk_penalty_count"] == 0
    # Positive control: the same bundle DOES penalize at the default scale.
    manager._config.toolgraph.risk_penalty_scale = 1.0
    manager._apply_toolgraph_policy_snapshot(manager._toolgraph_policy_snapshot)
    assert manager._toolgraph_risk_penalties == {("srv", live_tool.name): 0.8}


def test_switching_from_stdio_to_bundle_drops_the_stdio_coverage(tmp_path: Path):
    """#918 round 3: a live source switch must retire the OLD source's coverage.

    Bundle decisions are rebound against the live catalog on every refresh, so
    a bundle covers whatever exists now and "unconsulted" is not a state it can
    produce. Leaving a previous stdio consult's coverage in place would make
    the bundle's own approvals unreachable: a tool the bundle explicitly allows
    but the retired stdio consult never saw would be withheld under strict as
    ``toolgraph_unconsulted``, with no verdict of the bundle's disagreeing.
    """
    manager, bundle_path, live_tool = _manager(tmp_path)
    # A previous stdio consult, covering only a tool that no longer matters.
    manager._toolgraph_state_owner = "stdio"
    manager._toolgraph_consulted_keys = frozenset({("srv", "something-else")})

    _write_bundle(bundle_path, _bundle(live_tool))
    manager._refresh_toolgraph_bundle(startup=True)

    assert manager._toolgraph_state_owner == "bundle"
    assert manager._toolgraph_consulted_keys is None
    advertised = [i.prefixed_name for i in manager.get_proxy_tools()]
    assert advertised == [f"srv__{live_tool.name}"], (
        "a bundle-approved tool was withheld by the retired stdio consult's coverage"
    )
    assert manager._advertised_reject_reasons == {}


def test_switching_from_stdio_to_bundle_drops_the_stdio_from_cache(tmp_path):
    """A freshly read bundle must not report the retired consult's provenance.

    ``from_cache`` answers "is this decision current?" for the *stdio* consult,
    whose verdict a #494 cache hit can supply. Bundle adoption reads the
    artifact live every time, so carrying that flag across the owner change
    would tell an operator a bundle they just published is being served from a
    cache — the one question the field exists to answer, answered wrongly
    (#919).
    """
    manager, bundle_path, live_tool = _manager(tmp_path)
    # A previous stdio consult whose verdict came from the consult cache.
    manager._toolgraph_state_owner = "stdio"
    manager._toolgraph_from_cache = True

    _write_bundle(bundle_path, _bundle(live_tool))
    manager._refresh_toolgraph_bundle(startup=True)

    assert manager._toolgraph_state_owner == "bundle"
    status = manager.get_toolgraph_status()
    assert status is not None
    assert status["source"] == "bundle"
    assert status["from_cache"] is False, (
        "a live bundle read reported the retired stdio consult's cache provenance"
    )


def test_a_failed_rebind_leaves_the_previous_verdict_in_force(tmp_path: Path, monkeypatch):
    """A binding bug must not empty the enforcement maps into fail-open.

    ``_apply_toolgraph_policy_snapshot`` builds its maps in locals and only
    then publishes them, so an exception mid-bind leaves the PREVIOUS verdict
    standing — stale, but still enforcing. Clearing shared state before the
    apply would replace that with empty maps, and no later refresh would
    repair them: the new stamp is already published, and the bound catalog
    revision still equals the live one, so the same-stamp path finds nothing to
    rebind. Every tool would stay silently allowed for the rest of the session.
    """
    manager, bundle_path, live_tool = _manager(tmp_path)
    _write_bundle(bundle_path, _bundle(live_tool, decision="rejected"))
    manager._refresh_toolgraph_bundle(startup=True)
    before = dict(manager._toolgraph_external_rejects)
    assert before, "precondition: the first bundle must reject the live tool"
    before_penalties = dict(manager._toolgraph_risk_penalties)
    before_facts = dict(manager._toolgraph_graph_facts)
    assert before_penalties and before_facts, "precondition: the bind recorded enrichment"
    # Seeded so the provenance clear is pinned to the same barrier: it must not
    # run either until the bind that justifies it has succeeded.
    manager._toolgraph_from_cache = True

    # A new artifact (fresh stamp, so the adopt path runs) whose bind raises.
    def _boom(*args, **kwargs):
        raise RuntimeError("binding bug")

    monkeypatch.setattr(manager_mod, "tool_contract_digest", _boom)
    _write_bundle(bundle_path, _bundle(live_tool, decision="eligible"))
    with pytest.raises(RuntimeError):
        manager._refresh_toolgraph_bundle()

    assert manager._toolgraph_external_rejects == before, (
        "a bind failure emptied the enforcement maps, silently allowing every tool"
    )
    assert manager._toolgraph_risk_penalties == before_penalties
    assert manager._toolgraph_graph_facts == before_facts
    assert manager._toolgraph_from_cache is True, (
        "provenance was retired for a bundle whose decisions never bound"
    )


def test_a_failed_bind_publishes_no_part_of_the_new_bundle(tmp_path: Path, monkeypatch):
    """Identity and decisions move together, or not at all (#940).

    Binding sits outside the reject barrier on purpose — a bug there is not an
    invalid artifact — but it can still raise. Publishing the new bundle's
    snapshot, digest and generation ahead of it would leave status reporting
    the artifact that failed to bind over the decisions of the one still
    enforcing, and settle there for good: the stamp would already match, so the
    same-stamp path is all any later refresh would run, and it rebinds only
    when the catalog revision moved.
    """
    manager, bundle_path, live_tool = _manager(tmp_path)
    _write_bundle(bundle_path, _bundle(live_tool, decision="rejected"))
    manager._refresh_toolgraph_bundle(startup=True)
    before = manager.get_toolgraph_status()
    before_rejects = dict(manager._toolgraph_external_rejects)

    def _boom(*args, **kwargs):
        raise RuntimeError("binding bug")

    monkeypatch.setattr(manager_mod, "tool_contract_digest", _boom)
    # A different bundle: new generation and a new digest, so adopting any part
    # of it is visible in the reported identity.
    doc = _bundle(live_tool, decision="eligible")
    doc["graph_state"]["generation"] = 99
    _write_bundle(bundle_path, doc)
    with pytest.raises(RuntimeError):
        manager._refresh_toolgraph_bundle()

    after = manager.get_toolgraph_status()
    assert after["graph_generation"] == before["graph_generation"], (
        "status reported the generation of a bundle whose decisions never bound"
    )
    assert after["bundle_digest"] == before["bundle_digest"]
    assert manager._toolgraph_external_rejects == before_rejects

    # And it retries rather than settling: the stamp was never published, so a
    # later refresh re-enters adoption instead of the same-stamp rebind.
    monkeypatch.undo()
    manager._refresh_toolgraph_bundle()
    assert manager.get_toolgraph_status()["graph_generation"] == 99
    assert manager._toolgraph_external_rejects == {}


def test_parser_accepts_additive_fields_and_pins_exact_bytes():
    doc = _bundle(_tool())
    doc["future"] = {"safe": True}
    payload = canonical_json_bytes(doc)
    snapshot = parse_policy_bundle(payload, expected_agent="stm-proxy", expected_profile="strict")
    assert snapshot.instance_id == "graph-1"
    assert snapshot.generation == 7
    assert len(snapshot.bundle_digest) == 64


def test_toolgraph_golden_fixtures_pin_cross_repo_bytes_and_digest():
    root = files("memtomem_stm.data").joinpath("toolgraph-contract-v1")
    fixture = json.loads(root.joinpath("tool-contract-v1.json").read_text(encoding="utf-8"))
    contract = fixture["contract"]
    annotations = SimpleNamespace(
        read_only_hint=contract["read_only_hint"],
        destructive_hint=contract["destructive_hint"],
        idempotent_hint=contract["idempotent_hint"],
        open_world_hint=contract["open_world_hint"],
    )
    digest = tool_contract_digest(
        server=contract["server"],
        name=contract["name"],
        description=contract["description"],
        input_schema=contract["input_schema"],
        annotations=annotations,
    )
    assert digest == fixture["expected_digest"]

    payload = root.joinpath("policy-bundle-v1.json").read_bytes()
    expected_bundle_digest = root.joinpath("policy-bundle-v1.sha256").read_text().strip()
    snapshot = parse_policy_bundle(
        payload, expected_agent="fixture-agent", expected_profile="review"
    )
    assert snapshot.bundle_digest == expected_bundle_digest
    assert snapshot.decisions["도구-서버::publish"].contract_digest == digest
    document = json.loads(payload)
    assert document["fixture_extension"] == {"accepted": True}
    assert canonical_json_bytes(document) == payload


def test_toolgraph_rejected_golden_fixture_pins_reason_paths_and_exact_bytes():
    root = files("memtomem_stm.data").joinpath("toolgraph-contract-v1")
    payload = root.joinpath("policy-bundle-v1-rejected.json").read_bytes()
    expected = root.joinpath("policy-bundle-v1-rejected.sha256").read_text().strip()
    snapshot = parse_policy_bundle(
        payload, expected_agent="fixture-agent", expected_profile="strict"
    )
    assert snapshot.bundle_digest == expected
    decision = snapshot.decisions["도구-서버::publish"]
    assert decision.decision == "rejected"
    assert decision.reason == "DENY_VIOLATION"
    assert decision.reject_code == "toolgraph_deny_violation"
    document = json.loads(payload)
    assert document["tools"][0]["paths"] == [
        "(fixture-agent)-[:CAN_CALL]->(도구-서버::publish)-[:WRITES]->"
        "(file:///demo/drafts)-[:GOVERNED_BY]->(draft-publish-deny)"
    ]
    assert canonical_json_bytes(document) == payload


def test_vendored_contract_schema_accepts_reference_bundle():
    assert _schema_errors(_bundle(_tool())) == []
    rejected = json.loads(
        files("memtomem_stm.data")
        .joinpath("toolgraph-contract-v1", "policy-bundle-v1-rejected.json")
        .read_text(encoding="utf-8")
    )
    assert _schema_errors(rejected) == []


class TestSchemaParserConformance:
    """The vendored schema and the hand-written parser deliberately diverge.

    Equivalence relation: this matrix covers DOCUMENT-INTRINSIC constraints only.
    The parser also rejects an ``agent``/``profile`` that does not match the
    caller's ``expected_*`` — that is caller-context binding the schema cannot
    express, not a divergence, so it is out of scope here.

    | mutation                            | schema | parser |
    |-------------------------------------|--------|--------|
    | created_at missing / wrong type      | reject | accept |
    | risk_score key absent                | reject | accept |
    | unknown reason on a rejected row     | reject | accept |
    | non-string reason on an eligible row | reject | accept |
    | extra key in graph_state             | reject | accept |
    | profile outside the enum             | reject | accept |
    | paths wrong type (outer or item)     | reject | accept |
    | duplicate tool_key, exact-copy rows  | reject | reject |
    | duplicate tool_key, differing rows   | accept | reject |
    | graph_state.generation as 1.0        | accept | reject |

    Since toolgraph#41 the parser-tolerant rows split three ways:

    - **Contract-blessed** — the schema's MAY-ignore prose now covers tolerating
      ``created_at`` (any state), an absent ``risk_score``, an unknown reason on
      a rejected row (generic mapping via
      ``tool_eligibility._TOOLGRAPH_REASON_MAP``), a non-string reason on an
      eligible row, and ``paths`` in any state.
    - **Deliberate local design, not blessed** — a free-string profile
      (``ToolgraphConfig.query_profile``); the schema enum is unconditional.
    - **Local leniency, not blessed** — extra ``graph_state`` keys; the schema
      declares that object closed by design (extending it is a schema_version
      bump), so this parser is simply more tolerant than the contract asks.

    Duplicate ``tool_key`` is likewise no longer a divergence in substance. The
    contract now declares such a bundle invalid and says consumers MUST NOT
    arbitrate between conflicting rows, so rejecting is conforming — the schema
    simply cannot express the rule for differing rows (``uniqueItems`` compares
    whole items), which is why the prose carries it and this row still reads
    accept/reject.

    That leaves ``generation: 1.0`` as the one live availability risk: a
    schema-valid bundle is still withheld wholesale. Only a lexical rule could
    close it, so the contract documents the producer's int-literal obligation
    instead.

    Every test asserts BOTH verdicts, so a change on either side of the vendored
    contract flips a test rather than drifting silently.
    """

    def test_created_at_violations_fail_schema_but_parse(self):
        missing = _bundle(_tool())
        del missing["created_at"]
        assert _schema_rejects(missing, validator="required", at=[], names="created_at")
        assert _parse(missing).instance_id == "graph-1"

        mistyped = _bundle(_tool())
        mistyped["created_at"] = 123
        assert _schema_rejects(mistyped, validator="type", at=["created_at"], names="string")
        assert _parse(mistyped).instance_id == "graph-1"

    def test_absent_risk_score_fails_schema_but_parses_as_none(self):
        doc = _bundle(_tool())
        del doc["tools"][0]["risk_score"]
        assert _schema_rejects(doc, validator="required", at=["tools", 0], names="risk_score")
        assert _parse(doc).decisions["graph-srv::read"].risk_score is None

    def test_unknown_reject_reason_fails_schema_but_maps_to_generic_code(self):
        doc = _bundle(_tool(), decision="rejected")
        doc["tools"][0]["reason"] = "SOME_FUTURE_REASON"
        assert _schema_rejects(
            doc, validator="enum", at=["tools", 0, "reason"], names="SOME_FUTURE_REASON"
        )
        decision = _parse(doc).decisions["graph-srv::read"]
        assert decision.reason == "SOME_FUTURE_REASON"
        assert decision.reject_code == "toolgraph_rejected"

    def test_non_string_reason_on_eligible_row_fails_schema_but_normalizes_to_none(self):
        doc = _bundle(_tool())
        doc["tools"][0]["reason"] = 123
        assert _schema_rejects(doc, validator="enum", at=["tools", 0, "reason"], names="123")
        assert _parse(doc).decisions["graph-srv::read"].reason is None

    def test_extra_graph_state_key_fails_schema_but_parses(self):
        doc = _bundle(_tool())
        doc["graph_state"]["region"] = "kr"
        assert _schema_rejects(
            doc, validator="additionalProperties", at=["graph_state"], names="region"
        )
        assert _parse(doc).generation == 7

    def test_out_of_enum_profile_fails_schema_but_parses_when_expected(self):
        doc = _bundle(_tool(), profile="custom")
        assert _schema_rejects(doc, validator="enum", at=["profile"], names="custom")
        assert _parse(doc, profile="custom").profile == "custom"

    def test_paths_type_violations_fail_schema_but_parse(self):
        outer = _bundle(_tool())
        outer["tools"][0]["paths"] = 42
        assert _schema_rejects(outer, validator="type", at=["tools", 0, "paths"], names="array")
        assert _parse(outer).instance_id == "graph-1"

        item = _bundle(_tool())
        item["tools"][0]["paths"] = [123]
        assert _schema_rejects(item, validator="type", at=["tools", 0, "paths", 0], names="string")
        assert _parse(item).instance_id == "graph-1"

    def test_exact_duplicate_rows_now_fail_schema_and_parser(self):
        """The ``uniqueItems`` backstop (toolgraph#41) covers only this case."""
        doc = _bundle(_tool())
        doc["tools"].append(dict(doc["tools"][0]))
        assert _schema_rejects(doc, validator="uniqueItems", at=["tools"], names="non-unique")
        with pytest.raises(PolicyBundleError, match="duplicate tool_key"):
            _parse(doc)

    def test_duplicate_tool_key_passes_schema_but_parser_rejects(self):
        """uniqueItems could not catch this either: the rows differ.

        Rejecting is contract-conforming — the bundle is invalid per the
        ``tools`` prose — but the schema alone cannot say so, which is exactly
        why the uniqueness rule is normative prose rather than a keyword.
        """
        doc = _bundle(_tool())
        twin = dict(doc["tools"][0])
        twin["risk_score"] = 0.2
        doc["tools"].append(twin)
        assert _schema_errors(doc) == []
        with pytest.raises(PolicyBundleError, match="duplicate tool_key"):
            _parse(doc)

    def test_float_generation_passes_schema_but_parser_rejects(self):
        """Draft 2020-12 reads a mathematically integral 1.0 as an integer."""
        doc = _bundle(_tool())
        doc["graph_state"]["generation"] = 1.0
        assert _schema_errors(doc) == []
        with pytest.raises(PolicyBundleError, match="generation"):
            _parse(doc)


@pytest.mark.parametrize("version", [0, 2, "1", True])
def test_parser_rejects_unknown_schema_versions(version):
    doc = _bundle(_tool())
    doc["schema_version"] = version
    with pytest.raises(PolicyBundleError, match="schema_version"):
        parse_policy_bundle(
            canonical_json_bytes(doc), expected_agent="stm-proxy", expected_profile="strict"
        )


@pytest.mark.parametrize("tool_key", ["server", "::tool", "server::", "a:b::c", "a::b:c"])
def test_parser_matches_schema_for_qualified_tool_keys(tool_key):
    doc = _bundle(_tool())
    doc["tools"][0]["tool_key"] = tool_key
    with pytest.raises(PolicyBundleError, match="tool_key must be server-qualified"):
        parse_policy_bundle(
            canonical_json_bytes(doc), expected_agent="stm-proxy", expected_profile="strict"
        )


@pytest.mark.asyncio
async def test_strict_list_and_direct_call_use_same_denial(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool, decision="rejected"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)

    assert manager.get_proxy_tools() == []
    with pytest.raises(ToolError, match="toolgraph_deny_violation"):
        await manager.call_tool("srv", "read", {})


@pytest.mark.asyncio
async def test_strict_call_gate_runs_before_pipeline_and_reloads_atomically(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    initial_stamp = manager._toolgraph_bundle_stamp
    initial_digest = manager._toolgraph_bundle_digest
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"

    _write_bundle(path, _bundle(tool, decision="rejected"))
    with pytest.raises(ToolError, match="toolgraph_deny_violation"):
        await manager.call_tool("srv", "read", {})
    # Runs on Windows CI too: replacement must change the observed stamp and
    # adopt the new exact-byte digest before the denial reaches the call gate.
    assert manager._toolgraph_bundle_stamp != initial_stamp
    assert manager._toolgraph_bundle_digest != initial_digest
    manager._call_tool_guarded.assert_awaited_once()


@pytest.mark.asyncio
async def test_unchanged_bundle_rebinds_once_after_live_catalog_change(tmp_path, monkeypatch):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    digest_spy = Mock(wraps=manager_mod.tool_contract_digest)
    monkeypatch.setattr(manager_mod, "tool_contract_digest", digest_spy)
    manager._connections["srv"].session.list_tools.return_value = SimpleNamespace(
        tools=[tool, _tool("new_tool")]
    )
    await manager._refresh_server_tools("srv")
    manager._call_tool_guarded = AsyncMock(return_value=("unexpected", False))

    with pytest.raises(ToolError, match="toolgraph_unmapped"):
        await manager.call_tool("srv", "new_tool", {})
    assert digest_spy.call_count == 1
    with pytest.raises(ToolError, match="toolgraph_unmapped"):
        await manager.call_tool("srv", "new_tool", {})
    assert digest_spy.call_count == 1
    manager._call_tool_guarded.assert_not_awaited()


@pytest.mark.asyncio
async def test_unchanged_bundle_does_not_rehash_catalog_on_list_or_call(tmp_path, monkeypatch):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    digest_spy = Mock(wraps=manager_mod.tool_contract_digest)
    monkeypatch.setattr(manager_mod, "tool_contract_digest", digest_spy)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))

    assert [item.original_name for item in manager.get_proxy_tools()] == ["read"]
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert await manager.call_tool("srv", "read", {}) == "ok"
    digest_spy.assert_not_called()


@pytest.mark.asyncio
async def test_review_keeps_tool_and_records_would_block(tmp_path):
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review", decision="rejected"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))

    assert [item.original_name for item in manager.get_proxy_tools()] == ["read"]
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["would_block_calls"] == 1

    path.write_text("broken", encoding="utf-8")
    assert await manager.call_tool("srv", "read", {}) == "ok"
    status = manager.get_toolgraph_status()
    assert status["using_last_known_good"] is True
    assert status["would_block_calls"] == 2


@pytest.mark.asyncio
async def test_explore_bundle_rejection_is_non_enforcing(tmp_path):
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.EXPLORE)
    _write_bundle(path, _bundle(tool, profile="explore", decision="rejected"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))

    assert [item.original_name for item in manager.get_proxy_tools()] == ["read"]
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["would_block_calls"] == 0


@pytest.mark.asyncio
async def test_refresh_failure_under_strict_denies_the_call(tmp_path):
    """A refresh failure under strict withholds everything, and the call-time
    verdict must act on it.

    ``_reject_toolgraph_bundle`` records ``_toolgraph_withhold_all`` from LIVE
    config; ``_enforce_toolgraph_call_policy`` must take its strict/review
    verdict from the same place. Splitting them across two generations (#871
    threaded a request snapshot in here for one revision) lets a request whose
    pinned profile says ``review`` walk past a withhold the live ``strict``
    profile had just recorded — the enforcement path allowing a call while its
    own state says withhold-everything.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    _write_bundle(path, _bundle(tool, profile="strict"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)

    path.unlink()  # next refresh fails

    with pytest.raises(Exception) as excinfo:
        manager._enforce_toolgraph_call_policy("srv", tool.name)
    assert "Policy denied" in str(excinfo.value)
    assert manager._toolgraph_withhold_all is not None
    assert manager._toolgraph_degraded is True


@pytest.mark.asyncio
async def test_start_threads_one_generation_into_the_bundle_refresh(tmp_path):
    """``start()`` decides enablement, source AND refresh on ONE read.

    The reload is armed at the exact moment that matters: the gate has already
    read ``enabled``/``source`` and chosen the bundle path, and the very next
    loader read — the one the refresh would take for itself — returns a
    generation whose source is ``stdio``. A refresh reading live then returns
    at its own source gate and adopts NOTHING, leaving a strict profile with
    enforcement enabled and no verdict: worse than either branch alone, and
    silent. Threading the gate's own read down is what makes that unreachable.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    _write_bundle(path, _bundle(tool, profile="strict"))

    bundle_cfg = manager._config
    stdio_cfg = bundle_cfg.model_copy(
        update={"toolgraph": bundle_cfg.toolgraph.model_copy(update={"source": "stdio"})}
    )
    armed = [False]

    def gated_get():
        return stdio_cfg if armed[0] else bundle_cfg

    manager._config_loader.get = gated_get

    real_refresh = manager._refresh_toolgraph_bundle

    def spy_refresh(**kwargs):
        # The gate has chosen bundle; everything read from here on says stdio.
        armed[0] = True
        return real_refresh(**kwargs)

    manager._refresh_toolgraph_bundle = spy_refresh

    consulted: list[object] = []

    async def spy_consult(cfg=None):
        consulted.append(cfg)

    manager._consult_toolgraph = spy_consult

    await manager.start()

    assert consulted == [], "the gate chose bundle; the stdio consult must not have run"
    assert manager._toolgraph_policy_snapshot is not None, (
        "the refresh returned without adopting — it read a generation the gate "
        "that selected it never saw"
    )
    assert manager._toolgraph_degraded is False


@pytest.mark.asyncio
async def test_bundle_mode_loader_read_counts(tmp_path):
    """#871 read-count ceiling with bundle enforcement ON.

    The per-request snapshot work advertises 2 reads in steady state, but that
    figure is measured with Toolgraph DISABLED. Bundle mode is excluded from
    the request snapshot — enforcement decides on live config — so it needs its
    own ceiling, pinned here rather than inferred from the disabled-path number.

    Enforcement takes ONE live read and threads it through the refresh, the
    rejection and the verdict, so bundle mode now costs the same 2 reads as the
    disabled path (request snapshot + enforcement's own). Letting each of those
    steps read for itself is what made this 5.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    _write_bundle(path, _bundle(tool, profile="strict"))
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))

    calls = count_loader_reads(manager)

    await manager.call_tool("srv", tool.name, {})
    # request snapshot + enforcement's single live read (adoption included)
    assert calls[0] == 2, f"bundle adoption: expected 2 loader reads, got {calls[0]}"

    calls[0] = 0
    await manager.call_tool("srv", tool.name, {})
    assert calls[0] == 2, f"bundle steady state: expected 2 loader reads, got {calls[0]}"


def _reload_config(manager, tmp_path, payload: dict) -> None:
    """Rewrite the manager's config file and force its mtime past the last read."""
    import os

    cfg_file = tmp_path / "proxy.json"
    cfg_file.write_text(json.dumps(payload))
    seen = manager._config_loader._mtime
    os.utime(cfg_file, (seen + 10, seen + 10))


def _bundle_config(path: Path, *, profile: str = "strict", enabled: bool = True) -> dict:
    return {
        "enabled": True,
        "upstream_servers": {"srv": {"prefix": "srv", "compression": "none"}},
        "exposure": {"profile": profile},
        "toolgraph": {
            "enabled": enabled,
            "source": "bundle",
            "bundle_path": str(path),
            "agent_id": "stm-proxy",
            "query_profile": profile,
            "server_name_map": {"srv": "graph-srv"},
        },
    }


@pytest.mark.asyncio
async def test_disabling_toolgraph_retires_its_verdicts(tmp_path):
    """Turning Toolgraph off must retire the verdicts it produced.

    Enforcement state outlives the request that produced it by design, so
    nothing retired it when the config that produced it went away: the refresh
    returned at the disabled gate with the maps intact, and ``get_proxy_tools``
    kept handing those rejects to the exposure filter. The tool stayed
    withheld by a feature the operator had switched off, and only a restart
    cleared it.

    This exercises the exposure CHOKE POINT, which is what the retirement
    fixes. It is deliberately not a claim about the live client's tool list:
    ``server.py`` registers ``get_proxy_tools()`` once at startup, so a tool
    withheld then stays absent until a restart re-registers it. Call-time
    enforcement is the half that recovers on the next request.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    # A bundle that maps a DIFFERENT graph server, so the live tool binds
    # UNMAPPED and is withheld — a verdict with a visible advertisement effect.
    doc = _bundle(tool, profile="strict")
    doc["tools"][0]["tool_key"] = f"renamed::{tool.name}"
    _write_bundle(path, doc)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert manager._toolgraph_external_rejects == {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}
    assert manager.get_proxy_tools() == [], "the tool must start withheld"

    _reload_config(manager, tmp_path, _bundle_config(path, enabled=False))
    assert manager._config.toolgraph.enabled is False

    assert manager.get_proxy_tools() != [], "a disabled Toolgraph still withheld the tool"
    assert manager._toolgraph_external_rejects == {}
    assert manager._toolgraph_policy_snapshot is None
    assert manager._toolgraph_bundle_stamp is None


@pytest.mark.asyncio
async def test_stdio_verdicts_survive_a_bundle_refresh(tmp_path):
    """The retirement above must not fire on state the bundle path does not own.

    ``get_proxy_tools`` refreshes on every build and the stdio consult writes
    the SAME verdict fields, so a retirement that inferred its owner from which
    fields are populated would wipe a stdio consult's verdict once per
    advertisement rebuild.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    stdio_cfg = _bundle_config(path)
    stdio_cfg["toolgraph"]["source"] = "stdio"
    _reload_config(manager, tmp_path, stdio_cfg)
    assert manager._config.toolgraph.source == "stdio"

    # Stand in for a completed stdio consult.
    manager._toolgraph_external_rejects = {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}
    manager._toolgraph_state_owner = "stdio"

    manager._refresh_toolgraph_bundle()

    assert manager._toolgraph_external_rejects == {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}, (
        "the bundle gate retired a verdict it did not produce"
    )


@pytest.mark.asyncio
async def test_bundle_rejection_does_not_inherit_stdio_verdicts(tmp_path):
    """A failed bundle must not relabel a stdio consult's verdicts as its own.

    The owner is a label, not a transfer of authority: leaving stdio-derived
    rejects in place while marking the state bundle-owned keeps them enforcing
    under a source that never produced them, and reports bundle enforcement as
    degraded at the same time.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    manager._toolgraph_external_rejects = {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}
    manager._toolgraph_risk_penalties = {("srv", tool.name): 0.5}
    manager._toolgraph_state_owner = "stdio"

    # No bundle on disk: the incoming source fails on its first refresh.
    _reload_config(manager, tmp_path, _bundle_config(path, profile="review"))
    manager._refresh_toolgraph_bundle()

    assert manager._toolgraph_state_owner == "bundle"
    assert manager._toolgraph_degraded is True
    assert manager._toolgraph_external_rejects == {}, "stdio verdicts survived as bundle state"
    assert manager._toolgraph_risk_penalties == {}


@pytest.mark.asyncio
async def test_disabling_toolgraph_retires_a_stdio_verdict_too(tmp_path):
    """Off means off, whichever source produced what is still enforcing.

    The retirement is owner-gated so a bundle refresh cannot wipe a stdio
    verdict — but that gate must not become a way for stdio state to outlive
    ``toolgraph.enabled: false``. Enabling stdio again stays restart-bound
    (the consult runs only in ``start()``); retiring is the half that must
    still happen, since serving a verdict from a source the operator switched
    off is worse than serving none.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    stdio_cfg = _bundle_config(path)
    stdio_cfg["toolgraph"]["source"] = "stdio"
    _reload_config(manager, tmp_path, stdio_cfg)
    manager._toolgraph_external_rejects = {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}
    manager._toolgraph_state_owner = "stdio"
    assert manager.get_proxy_tools() == [], "the stdio verdict must start in force"

    disabled = _bundle_config(path, enabled=False)
    disabled["toolgraph"]["source"] = "stdio"
    _reload_config(manager, tmp_path, disabled)
    assert manager._config.toolgraph.enabled is False

    assert manager.get_proxy_tools() != [], "a disabled Toolgraph still withheld the tool"
    assert manager._toolgraph_external_rejects == {}
    assert manager._toolgraph_state_owner is None


@pytest.mark.asyncio
async def test_strict_withhold_does_not_survive_a_move_to_review(tmp_path):
    """A withhold recorded under strict must not outlive the strict profile.

    ``filter_tools`` reads ``_toolgraph_withhold_all`` profile-independently,
    so a strict-era withhold left in place after a move to review keeps
    advertising nothing and reporting a strict verdict no live config agrees
    with. Fail-closed is strict's rule alone.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.STRICT)
    _write_bundle(path, _bundle(tool, profile="strict"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)

    path.unlink()  # every later refresh fails
    manager._refresh_toolgraph_bundle()
    assert manager._toolgraph_withhold_all == REASON_TOOLGRAPH_PROTOCOL_ERROR

    _reload_config(manager, tmp_path, _bundle_config(path, profile="review"))
    assert manager._config.exposure.profile is ExposureProfile.REVIEW

    manager._refresh_toolgraph_bundle()

    assert manager._toolgraph_withhold_all is None, "a strict-era withhold survived into review"
    assert manager._toolgraph_degraded is True, "review still degrades; only the withhold lifts"


@pytest.mark.asyncio
async def test_enforcement_verdict_agrees_with_the_state_it_records(tmp_path, caplog):
    """A reload landing mid-enforcement must not let the verdict and the
    withhold state it consults come from two different profiles.

    The failure this pins is one-directional and silent: ``review`` pinned at
    the top of enforcement, ``strict`` live by the time the refresh fails, so
    ``_reject_toolgraph_bundle`` records withhold-everything while the verdict
    reads the pinned ``review`` and only warns — the call is ALLOWED by a path
    whose own state says withhold. The loader here hands out a different
    generation on every read, which is the strongest form of that race: any
    step that takes its own read gets a profile no other step saw.
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    path.unlink()  # the next refresh fails

    review_cfg = manager._config
    strict_cfg = review_cfg.model_copy(
        update={"exposure": ExposureConfig(profile=ExposureProfile.STRICT)}
    )
    reads = [0]

    def flipping_get():
        # First read: review. Every later read in the same decision: strict.
        reads[0] += 1
        return review_cfg if reads[0] == 1 else strict_cfg

    manager._config_loader.get = flipping_get

    denied = False
    with caplog.at_level(logging.WARNING):
        try:
            manager._enforce_toolgraph_call_policy("srv", tool.name)
        except ToolError:
            denied = True

    # One read means no step could have seen a profile another step did not.
    assert reads[0] == 1, f"enforcement took {reads[0]} reads; the decision can split"
    assert manager._toolgraph_degraded is True, "the refresh must still have failed"
    # Every outcome named, so the test cannot pass by taking a third path:
    # the whole decision ran as REVIEW, which records no withhold and warns.
    assert manager._toolgraph_withhold_all is None, (
        "the rejection recorded strict's withhold while the verdict read review"
    )
    assert denied is False, "the verdict denied under a profile the rejection never used"
    assert any("reload rejected" in r.getMessage() for r in caplog.records), (
        "the rejection did not run at all; the test proves nothing"
    )


def test_enforcement_threads_one_generation_through_the_refresh():
    """Source-level companion to the two tests above.

    ``cfg_snap`` (a snapshot pinned before the upstream call) must never reach
    this path — that is the split #871 originally introduced. The refresh and
    the rejection take ``cfg_live`` instead: the caller's own live read, handed
    down so one decision cannot straddle a reload.
    """
    import inspect

    from memtomem_stm.proxy.manager import ProxyManager

    src = inspect.getsource(ProxyManager._enforce_toolgraph_call_policy)
    assert "cfg_snap" not in src, "enforcement must not evaluate a pinned profile"
    # Shape only — the behavior is pinned by the execution test above; this
    # catches a future edit that reintroduces an independent read here.
    assert src.count("self._config") == 1, (
        "enforcement must take exactly one live read and thread it down"
    )
    for name in ("_refresh_toolgraph_bundle", "_reject_toolgraph_bundle"):
        method_src = inspect.getsource(getattr(ProxyManager, name))
        assert "cfg_snap" not in method_src, f"{name} feeds persistent state; must read live"


@pytest.mark.asyncio
async def test_start_drops_stale_bundle_state_when_toolgraph_is_disabled(tmp_path):
    config = ProxyConfig(config_path=tmp_path / "missing.json", upstream_servers={})
    manager = ProxyManager(config, TokenTracker())
    await manager.start()
    manager._toolgraph_external_rejects = {("old", "tool"): "stale"}
    manager._toolgraph_risk_penalties = {("old", "tool"): 0.9}
    manager._toolgraph_withhold_all = "stale"
    manager._graph_generation = 99
    manager._toolgraph_degraded = True
    manager._toolgraph_degraded_reason = "stale"
    manager._toolgraph_policy_snapshot = object()
    manager._toolgraph_bundle_stamp = (1, 2, 3)
    manager._toolgraph_bundle_digest = "a" * 64
    manager._graph_instance_id = "old-instance"
    manager._toolgraph_would_block_calls = 7
    manager._tool_catalog_revision = 4
    manager._toolgraph_bound_catalog_revision = 4

    await manager.start()

    assert manager._toolgraph_external_rejects == {}
    assert manager._toolgraph_risk_penalties == {}
    assert manager._toolgraph_withhold_all is None
    assert manager._graph_generation is None
    assert manager._toolgraph_degraded is False
    assert manager._toolgraph_degraded_reason is None
    assert manager._toolgraph_policy_snapshot is None
    assert manager._toolgraph_bundle_stamp is None
    assert manager._toolgraph_bundle_digest is None
    assert manager._graph_instance_id is None
    assert manager._toolgraph_would_block_calls == 0
    assert manager._tool_catalog_revision == 0
    assert manager._toolgraph_bound_catalog_revision is None
    await manager.stop()


@pytest.mark.asyncio
async def test_review_rebinds_last_known_good_once_when_catalog_changes(tmp_path, monkeypatch):
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    path.write_text("broken", encoding="utf-8")
    digest_spy = Mock(wraps=manager_mod.tool_contract_digest)
    monkeypatch.setattr(manager_mod, "tool_contract_digest", digest_spy)
    manager._connections["srv"].session.list_tools.return_value = SimpleNamespace(
        tools=[tool, _tool("new_tool")]
    )
    await manager._refresh_server_tools("srv")
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))

    assert await manager.call_tool("srv", "new_tool", {}) == "ok"
    assert manager._toolgraph_external_rejects[("srv", "new_tool")] == REASON_TOOLGRAPH_UNMAPPED
    assert digest_spy.call_count == 1
    assert await manager.call_tool("srv", "new_tool", {}) == "ok"
    assert digest_spy.call_count == 1


def test_missing_and_contract_drift_are_fail_closed(tmp_path):
    manager, path, tool = _manager(tmp_path)
    missing = _bundle(tool)
    missing["tools"] = []
    _write_bundle(path, missing)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert manager._toolgraph_external_rejects[("srv", "read")] == REASON_TOOLGRAPH_UNMAPPED

    drifted = _bundle(tool)
    drifted["tools"][0]["tool_contract_digest"] = "c" * 64
    _write_bundle(path, drifted)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert manager._toolgraph_external_rejects[("srv", "read")] == REASON_TOOLGRAPH_DRIFTED


def test_invalid_startup_fails_strict_but_review_degrades(tmp_path):
    strict, strict_path, _ = _manager(tmp_path / "strict")
    strict_path.parent.mkdir(parents=True)
    strict_path.write_text("not json", encoding="utf-8")
    with pytest.raises(ToolgraphStartupError, match="Invalid Toolgraph policy bundle"):
        strict._refresh_toolgraph_bundle(force=True, startup=True)

    review, review_path, _ = _manager(tmp_path / "review", profile=ExposureProfile.REVIEW)
    review_path.parent.mkdir(parents=True)
    review_path.write_text("not json", encoding="utf-8")
    review._refresh_toolgraph_bundle(force=True, startup=True)
    status = review.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["withholding_all"] is None


_needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


def _bounded(call):
    """Run *call* in a daemon thread; a call that blocks fails instead of hanging."""
    outcome: list[BaseException | object] = []

    def _run() -> None:
        try:
            outcome.append(call())
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "blocked on a non-regular bundle path"
    assert len(outcome) == 1
    return outcome[0]


def _load(path: Path):
    return toolgraph_bundle_mod.load_policy_bundle(
        path, expected_agent="stm-proxy", expected_profile="strict"
    )


def _assert_not_a_regular_file(outcome: object, path: Path) -> None:
    # The refusal is a read failure (an OSError chained under the loader's own
    # error), not a malformed document: an empty read of a FIFO with no writer
    # would also fail JSON parsing, so the cause is what tells the two apart.
    assert isinstance(outcome, PolicyBundleError), outcome
    assert str(outcome).startswith(f"cannot read policy bundle {path}: ")
    assert isinstance(outcome.__cause__, OSError)
    assert outcome.__cause__.errno == errno.EINVAL


@_needs_fifo
def test_a_fifo_at_the_bundle_path_is_refused_instead_of_blocking(tmp_path):
    # #1622: read_bytes() on a FIFO with no writer blocks in open().
    path = tmp_path / "policy-bundle.json"
    os.mkfifo(path)
    _assert_not_a_regular_file(_bounded(lambda: _load(path)), path)


@_needs_fifo
def test_a_fifo_bundle_fails_strict_startup_and_degrades_review(tmp_path):
    # What `gateway mode strict` predicts: strict refuses to start.
    strict, strict_path, _ = _manager(tmp_path / "strict")
    strict_path.parent.mkdir(parents=True)
    os.mkfifo(strict_path)
    outcome = _bounded(lambda: strict._refresh_toolgraph_bundle(force=True, startup=True))
    assert isinstance(outcome, ToolgraphStartupError), outcome
    assert "Invalid Toolgraph policy bundle" in str(outcome)

    review, review_path, _ = _manager(tmp_path / "review", profile=ExposureProfile.REVIEW)
    review_path.parent.mkdir(parents=True)
    os.mkfifo(review_path)
    assert _bounded(lambda: review._refresh_toolgraph_bundle(force=True, startup=True)) is None
    status = review.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["withholding_all"] is None


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX character device")
def test_a_device_at_the_bundle_path_is_refused_without_being_opened(monkeypatch):
    # The type is checked before the open, so a device already in place is
    # never opened at all (its open() could block or have side effects).
    device = Path(os.devnull)
    real_open = os.open
    opened: list[str] = []

    def _spy(file, *args, **kwargs):
        if os.fspath(file) == os.fspath(device):
            opened.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", _spy)
    _assert_not_a_regular_file(_bounded(lambda: _load(device)), device)
    assert opened == []


def _swap_on_open(monkeypatch, path: Path, replace) -> list[int]:
    """Replace *path* by ``replace(path)`` just before its first ``os.open``.

    Models a swap that lands after the loader's type check and before its open:
    only the check of the opened descriptor can refuse it. Returns the fds the
    real ``os.open`` handed out for *path*, so a test can tell the hook ran.
    """
    real_open = os.open
    fds: list[int] = []

    def _hook(file, *args, **kwargs):
        if os.fspath(file) != os.fspath(path):
            return real_open(file, *args, **kwargs)
        if not fds:
            path.unlink()
            replace(path)
        fd = real_open(file, *args, **kwargs)
        fds.append(fd)
        return fd

    monkeypatch.setattr(os, "open", _hook)
    return fds


@_needs_fifo
def test_a_fifo_swapped_in_after_the_type_check_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "policy-bundle.json"
    _write_bundle(path, _bundle(_tool()))
    fds = _swap_on_open(monkeypatch, path, os.mkfifo)
    _assert_not_a_regular_file(_bounded(lambda: _load(path)), path)
    assert len(fds) == 1, "the swap did not run"


@pytest.mark.skipif(sys.platform == "win32", reason="opening a directory is POSIX-only")
def test_a_directory_swapped_in_after_the_type_check_closes_its_descriptor(tmp_path, monkeypatch):
    # The fd check refuses the directory; the refusal must still close the fd
    # it opened, or every rejected retry leaks one.
    path = tmp_path / "policy-bundle.json"
    _write_bundle(path, _bundle(_tool()))
    fds = _swap_on_open(monkeypatch, path, os.mkdir)
    # Counted at the call rather than probed afterwards with fstat(): once the
    # fd is closed its number can be reused, and a probe would then see an
    # open fd that is not the loader's.
    real_close = os.close
    closes: list[int] = []

    def _close_spy(fd: int) -> None:
        if fds and fd == fds[0]:
            closes.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", _close_spy)
    _assert_not_a_regular_file(_bounded(lambda: _load(path)), path)
    assert len(fds) == 1, "the swap did not run"
    assert closes == fds, "the directory's descriptor was not closed exactly once"


def test_a_failing_fdopen_still_closes_the_descriptor(tmp_path, monkeypatch):
    # os.fdopen() can raise before it owns the fd (measured: IsADirectoryError
    # on a directory's fd, with the fd left open), so the loader closes the fd
    # itself rather than leaving that to the file object.
    path = tmp_path / "policy-bundle.json"
    _write_bundle(path, _bundle(_tool()))
    real_open, real_close = os.open, os.close
    opened: list[int] = []
    closes: list[int] = []

    def _open_spy(file, *args, **kwargs):
        fd = real_open(file, *args, **kwargs)
        if os.fspath(file) == os.fspath(path):
            opened.append(fd)
        return fd

    def _close_spy(fd: int) -> None:
        if fd in opened:
            closes.append(fd)
        real_close(fd)

    def _failing_fdopen(*args, **kwargs):
        raise OSError(errno.EIO, "injected fdopen failure")

    monkeypatch.setattr(os, "open", _open_spy)
    monkeypatch.setattr(os, "close", _close_spy)
    monkeypatch.setattr(os, "fdopen", _failing_fdopen)
    with pytest.raises(PolicyBundleError, match="injected fdopen failure"):
        _load(path)
    assert len(opened) == 1
    assert closes == opened


def test_unexpected_refresh_error_fails_strict_but_review_degrades(tmp_path, monkeypatch):
    # #866: only OSError/PolicyBundleError were caught around the bundle
    # reload, so any other exception class escaping it — here an internal
    # loader crash on a well-formed bundle — aborted the whole MCP server at
    # startup instead of degrading the toolgraph feature. It must ride the same
    # semantics as the expected ones: strict fails startup loudly with
    # ToolgraphStartupError, review degrades with a logged fault.
    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected loader crash")

    monkeypatch.setattr(manager_mod, "load_policy_bundle", _boom)

    strict, strict_path, tool = _manager(tmp_path / "strict")
    strict_path.parent.mkdir(parents=True)
    _write_bundle(strict_path, _bundle(tool))
    # "reload failed", not "invalid bundle": the artifact here is well-formed,
    # so naming it invalid would send the operator to republish a good file.
    with pytest.raises(ToolgraphStartupError, match="policy bundle reload failed"):
        strict._refresh_toolgraph_bundle(force=True, startup=True)

    review, review_path, tool = _manager(tmp_path / "review", profile=ExposureProfile.REVIEW)
    review_path.parent.mkdir(parents=True)
    _write_bundle(review_path, _bundle(tool))
    review._refresh_toolgraph_bundle(force=True, startup=True)
    status = review.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["withholding_all"] is None


def test_unexpected_runtime_refresh_error_does_not_crash_the_call_gate(tmp_path, monkeypatch):
    # The same reload runs on every proxied tools/call
    # (_enforce_toolgraph_call_policy) and each advertisement build; an
    # unexpected exception class there crashed the in-flight request. It must
    # degrade instead — and under the strict profile fail closed (withhold,
    # ToolError) rather than crash.
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)  # healthy load first

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected loader crash")

    monkeypatch.setattr(manager_mod, "load_policy_bundle", _boom)
    # Deterministic stamp invalidation: touch() depends on filesystem mtime
    # granularity; an explicit +1s utime always changes st_mtime_ns.
    before = path.stat()
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))
    with pytest.raises(ToolError, match="Policy denied"):
        manager._enforce_toolgraph_call_policy("srv", "read")
    assert manager.get_toolgraph_status()["withholding_all"] is not None


def test_unexpanded_user_bundle_path_rejects_instead_of_escaping(tmp_path):
    # Path.expanduser() raises RuntimeError (not OSError) for ``~nosuchuser``
    # on POSIX; that ran OUTSIDE the reload barrier, so review startup still
    # died with the raw exception. Both profiles must take the rejection
    # semantics. (On Windows the class depends on the profile environment:
    # expanduser may resolve the path, leaving stat() to raise OSError, or
    # raise RuntimeError itself. The asserted outcomes hold for both.)
    strict, _, _ = _manager(tmp_path / "strict")
    strict._config.toolgraph.bundle_path = Path("~mms-no-such-user-866/bundle.json")
    # The summary follows the exception family, which is what varies here
    # (RuntimeError -> "reload failed"; OSError -> "Invalid ... bundle"), so
    # pin only the shared stem.
    with pytest.raises(ToolgraphStartupError, match="Toolgraph policy bundle"):
        strict._refresh_toolgraph_bundle(force=True, startup=True)

    review, _, _ = _manager(tmp_path / "review", profile=ExposureProfile.REVIEW)
    review._config.toolgraph.bundle_path = Path("~mms-no-such-user-866/bundle.json")
    review._refresh_toolgraph_bundle(force=True, startup=True)
    assert review.get_toolgraph_status()["degraded"] is True


def test_transient_stat_failure_recovers_when_path_returns_unchanged(tmp_path):
    # A first-region rejection (expanduser/stat) must not stick: after a
    # transient failure the path can come back with the SAME (ino, size,
    # mtime_ns) stamp, and the unchanged-stamp early return would then skip
    # the full reload that clears degraded/withhold-all state. Rejection
    # therefore invalidates the stored stamp so the next refresh re-adopts.
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)  # healthy load

    hidden = path.with_suffix(".hidden")
    path.rename(hidden)  # stat -> OSError; rename preserves ino/size/mtime
    manager._refresh_toolgraph_bundle()
    assert manager.get_toolgraph_status()["withholding_all"] is not None

    hidden.rename(path)  # path recovers byte- and stamp-identical
    manager._refresh_toolgraph_bundle()
    status = manager.get_toolgraph_status()
    assert status["withholding_all"] is None
    assert status["degraded"] is False


def test_rebind_bug_on_unchanged_stamp_propagates_not_withholds(tmp_path, monkeypatch):
    # The unchanged-stamp catalog rebind is deliberately OUTSIDE the reject
    # barrier: an internal binding bug is a programming error, not an invalid
    # bundle, and reporting it as one would send the operator after the
    # artifact instead of the code. It stays loud.
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)  # healthy load

    manager._tool_catalog_revision += 1  # catalog moved; stamp unchanged

    def _boom(*args, **kwargs):
        raise RuntimeError("binding bug")

    monkeypatch.setattr(manager, "_apply_toolgraph_policy_snapshot", _boom)
    with pytest.raises(RuntimeError, match="binding bug"):
        manager._refresh_toolgraph_bundle()
    assert manager.get_toolgraph_status()["withholding_all"] is None


def test_bundle_mode_rejects_profile_split_brain(tmp_path):
    manager, path, tool = _manager(tmp_path)
    manager._config.toolgraph.query_profile = "review"
    _write_bundle(path, _bundle(tool))
    with pytest.raises(ToolgraphStartupError, match="query_profile must match"):
        manager._refresh_toolgraph_bundle(force=True, startup=True)


def test_gateway_mode_preview_then_atomic_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "proxy.json"
    config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
    runner = CliRunner()

    preview = runner.invoke(cli, ["gateway", "mode", "review", "--config", str(config)])
    assert preview.exit_code == 0, preview.output
    assert "Preview only" in preview.output
    assert "toolgraph" not in json.loads(config.read_text())

    applied = runner.invoke(cli, ["gateway", "mode", "review", "--config", str(config), "--apply"])
    assert applied.exit_code == 0, applied.output
    saved = json.loads(config.read_text())
    assert saved["exposure"]["profile"] == "review"
    assert saved["toolgraph"]["source"] == "bundle"
    assert saved["toolgraph"]["query_profile"] == "review"


@pytest.mark.parametrize("argv", [["gateway", "status"], ["gateway", "explain", "x__echo"]])
def test_gateway_invalid_config_error_omits_configured_values(tmp_path, monkeypatch, argv):
    # A model validator's rendered ``msg`` interpolates the rejected values;
    # both gateway commands must print ``loc (type)`` instead.
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "proxy.json"
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {
                    "x": {
                        "command": "echo",
                        "prefix": "x",
                        "reconnect_delay_seconds": 7777,
                        "max_reconnect_delay_seconds": 5,
                    }
                },
            }
        )
    )

    result = CliRunner().invoke(cli, [*argv, "--config", str(config)])

    assert result.exit_code != 0
    assert (
        "invalid proxy config: 1 validation error(s): upstream_servers.x (value_error)"
        in result.output
    )
    assert "7777" not in result.output


def test_gateway_mode_preview_does_not_mutate_loaded_config(monkeypatch):
    data = {"enabled": True, "upstream_servers": {}}
    monkeypatch.setattr(proxy_cli, "_load", lambda _path: data)
    runner = CliRunner()

    preview = runner.invoke(cli, ["gateway", "mode", "review", "--config", "unused.json"])

    assert preview.exit_code == 0, preview.output
    assert data == {"enabled": True, "upstream_servers": {}}


def test_gateway_mode_strict_apply_warns_until_bundle_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "proxy.json"
    config.write_text(json.dumps({"enabled": True, "upstream_servers": {}}))
    missing = tmp_path / "not-published.json"
    runner = CliRunner()

    warned = runner.invoke(
        cli,
        [
            "gateway",
            "mode",
            "strict",
            "--config",
            str(config),
            "--bundle",
            str(missing),
            "--apply",
        ],
    )
    assert warned.exit_code == 0, warned.output
    assert "strict mode will refuse to start" in warned.output

    _write_bundle(missing, _bundle(_tool()))
    ready = runner.invoke(
        cli,
        [
            "gateway",
            "mode",
            "strict",
            "--config",
            str(config),
            "--bundle",
            str(missing),
            "--apply",
        ],
    )
    assert ready.exit_code == 0, ready.output
    assert "strict mode will refuse to start" not in ready.output


def test_gateway_status_and_explain_bundle(tmp_path):
    config = tmp_path / "proxy.json"
    bundle = tmp_path / "bundle.json"
    document = _bundle(_tool())
    document["tools"][0]["risk_score"] = None
    _write_bundle(bundle, document)
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {},
                "exposure": {"profile": "strict"},
                "toolgraph": {
                    "enabled": True,
                    "source": "bundle",
                    "bundle_path": str(bundle),
                    "agent_id": "stm-proxy",
                    "query_profile": "strict",
                },
            }
        )
    )
    runner = CliRunner()
    status = runner.invoke(cli, ["gateway", "status", "--config", str(config), "--json"])
    assert status.exit_code == 0, status.output
    assert json.loads(status.output)["valid"] is True

    explain = runner.invoke(
        cli,
        ["gateway", "explain", "graph-srv::read", "--config", str(config), "--json"],
    )
    assert explain.exit_code == 0, explain.output
    assert json.loads(explain.output)["decision"] == "eligible"

    plain = runner.invoke(
        cli,
        ["gateway", "explain", "graph-srv::read", "--config", str(config)],
    )
    assert plain.exit_code == 0, plain.output
    assert "risk score: n/a" in plain.output


# ---------------------------------------------------------------------------
# gateway status / explain read the config the way the server starts (#1583)
# ---------------------------------------------------------------------------

_GATEWAY_ENV = "MEMTOMEM_STM_PROXY__"


def _gateway_file(tmp_path: Path, *, agent: str = "stm-proxy", decision: str = "eligible"):
    """A strict bundle config whose bundle is valid for ``agent``."""
    config = tmp_path / "proxy.json"
    bundle = tmp_path / f"bundle-{agent}.json"
    document = _bundle(_tool(), decision=decision)
    document["agent"] = agent
    _write_bundle(bundle, document)
    config.write_text(
        json.dumps(
            {
                "enabled": True,
                "upstream_servers": {},
                "exposure": {"profile": "strict"},
                "toolgraph": {
                    "enabled": True,
                    "source": "bundle",
                    "bundle_path": str(bundle),
                    "agent_id": agent,
                    "query_profile": "strict",
                },
            }
        )
    )
    return config, bundle


def _gateway_json(argv: list[str], config: Path) -> tuple[int, dict]:
    result = CliRunner().invoke(cli, ["gateway", *argv, "--config", str(config), "--json"])
    return result.exit_code, json.loads(result.stdout)


def _gateway_human(argv: list[str], config: Path):
    return CliRunner().invoke(cli, ["gateway", *argv, "--config", str(config)])


def test_gateway_status_applies_an_inherited_toolgraph_disable(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__ENABLED", "false")

    code, document = _gateway_json(["status"], config)

    assert code == 0, document
    assert document["enabled"] is False
    assert "valid" not in document
    assert document["env_overrides"] == ["toolgraph.enabled"]
    assert document["proxy_enabled"] is True


def test_gateway_status_and_explain_apply_env_agent_and_bundle(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    reviewer = tmp_path / "reviewer"
    reviewer.mkdir()
    _, reviewer_bundle = _gateway_file(reviewer, agent="reviewer", decision="rejected")
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__AGENT_ID", "reviewer")
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(reviewer_bundle))

    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["agent"] == "reviewer"
    assert status["bundle_path"] == str(reviewer_bundle)
    assert status["valid"] is True
    assert status["env_overrides"] == ["toolgraph.agent_id", "toolgraph.bundle_path"]

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 0, explain
    assert explain["decision"] == "rejected"
    assert explain["env_overrides"] == ["toolgraph.agent_id", "toolgraph.bundle_path"]


def test_gateway_commands_apply_an_env_profile(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "review")

    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["profile"] == "review"
    assert status["valid"] is False
    assert status["env_overrides"] == ["exposure.profile"]

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 1
    assert explain["error"] == "profile_mismatch"


def test_gateway_commands_without_env_report_no_overrides(tmp_path):
    config, _ = _gateway_file(tmp_path)

    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["env_overrides"] == []
    assert status["proxy_enabled"] is True
    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 0, explain
    assert explain["env_overrides"] == []
    assert explain["proxy_enabled"] is True
    assert explain["toolgraph_enabled"] is True
    assert explain["profile"] == "strict"

    human = _gateway_human(["status"], config)
    assert human.exit_code == 0, human.output
    assert "environment overrides" not in human.output
    assert "  active: graph generation 7" in human.output
    plain = _gateway_human(["explain", "graph-srv::read"], config)
    assert plain.exit_code == 0, plain.output
    assert "environment overrides" not in plain.output
    assert "not applied" not in plain.output


@pytest.mark.parametrize("argv", [["status"], ["explain", "graph-srv::read"]])
@pytest.mark.parametrize(
    ("name", "value"),
    [("MEMTOMEM_STM_PROXY", "[]"), ("MEMTOMEM_STM_LOG_LEVEL", "bogus-1583")],
    ids=["bare-proxy-not-object", "non-proxy-setting"],
)
def test_gateway_commands_fail_when_the_server_cannot_start(
    tmp_path, monkeypatch, argv, name, value
):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(name, value)

    code, document = _gateway_json(argv, config)

    assert code == 1
    assert document["error"] == "config_invalid"
    assert document["message"].startswith(
        "runtime configuration invalid — the server cannot start: "
    )
    assert "bogus-1583" not in document["message"]


def test_gateway_status_describes_an_env_only_policy_when_the_file_is_missing(
    tmp_path, monkeypatch
):
    _, bundle = _gateway_file(tmp_path)
    missing = tmp_path / "absent.json"
    for key, value in {
        "ENABLED": "true",
        "TOOLGRAPH__ENABLED": "true",
        "TOOLGRAPH__SOURCE": "bundle",
        "TOOLGRAPH__BUNDLE_PATH": str(bundle),
    }.items():
        monkeypatch.setenv(_GATEWAY_ENV + key, value)

    code, document = _gateway_json(["status"], missing)

    assert code == 0, document
    assert document["valid"] is True
    assert document["proxy_enabled"] is True
    assert document["env_overrides"] == [
        "enabled",
        "toolgraph.bundle_path",
        "toolgraph.enabled",
        "toolgraph.source",
    ]


def test_gateway_status_accepts_a_file_the_env_repairs(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    data = json.loads(config.read_text())
    data["exposure"]["profile"] = "bogus"
    config.write_text(json.dumps(data))
    monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "strict")

    code, document = _gateway_json(["status"], config)

    assert code == 0, document
    assert document["valid"] is True


@pytest.mark.parametrize("argv", [["status"], ["explain", "graph-srv::read"]])
def test_gateway_commands_fail_when_the_env_merge_fails(tmp_path, monkeypatch, argv):
    config, _ = _gateway_file(tmp_path)
    data = json.loads(config.read_text())
    data["upstream_servers"] = {"a": {"command": "echo", "prefix": "dup1583"}}
    config.write_text(json.dumps(data))
    monkeypatch.setenv(
        _GATEWAY_ENV + "UPSTREAM_SERVERS__B",
        json.dumps({"command": "echo", "prefix": "dup1583"}),
    )

    code, document = _gateway_json(argv, config)

    assert code == 1
    assert document["error"] == "config_invalid"
    assert document["message"].startswith("invalid proxy config: ")
    assert "dup1583" not in document["message"]
    assert document["path"] == str(config.resolve())


# ---------------------------------------------------------------------------
# gateway status reports the provenance advisory (#707)
# ---------------------------------------------------------------------------

_PROVENANCE_LINE = "provenance (this path, now):"


def _stub_findings(monkeypatch, findings: list[str]) -> list[Path]:
    """Replace the scan with a fixed answer; return the paths it was asked about."""
    seen: list[Path] = []

    def fake(path: Path) -> list[str]:
        seen.append(path)
        return list(findings)

    monkeypatch.setattr(toolgraph_bundle_mod, "bundle_provenance_warnings", fake)
    return seen


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission semantics")
def test_gateway_status_reports_a_replaceable_bundle_directory(tmp_path):
    config, bundle = _gateway_file(tmp_path)
    original_mode = stat.S_IMODE(tmp_path.stat().st_mode)
    tmp_path.chmod(0o777)
    try:
        code, document = _gateway_json(["status"], config)
        human = _gateway_human(["status"], config)
    finally:
        tmp_path.chmod(original_mode)

    assert code == 0, document
    # Advisory: the finding does not make the bundle invalid.
    assert document["valid"] is True
    findings = document["provenance_warnings"]
    # The directory this test opened, not some other finding that happens to
    # mention it (the bundle file sits inside it, so its own finding would).
    expected = f"{os.path.realpath(tmp_path)} lets group/other rename its entries"
    assert any(f.startswith(expected) for f in findings), findings
    assert human.exit_code == 0, human.output
    line = [ln for ln in human.output.splitlines() if _PROVENANCE_LINE in ln]
    assert len(line) == 1, human.output
    assert f"{len(findings)} advisory finding(s): " in line[0]
    assert _disp(expected) in line[0]


def test_gateway_status_reports_no_findings_without_claiming_safety(tmp_path, monkeypatch):
    config, bundle = _gateway_file(tmp_path)
    seen = _stub_findings(monkeypatch, [])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: True)

    code, document = _gateway_json(["status"], config)
    human = _gateway_human(["status"], config)

    assert code == 0, document
    assert "provenance_warnings" in document
    assert document["provenance_warnings"] == []
    assert seen and all(p == bundle for p in seen)
    assert (
        f"  {_PROVENANCE_LINE} no advisory findings "
        "(POSIX owner and mode bits only; ACLs not checked)"
    ) in human.output.splitlines()


def test_gateway_status_escapes_a_finding_onto_one_line(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    _stub_findings(monkeypatch, ["/a\nb is writable", "/c\x1b[31m is owned"])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: True)

    human = _gateway_human(["status"], config)

    assert human.exit_code == 0, human.output
    line = [ln for ln in human.output.splitlines() if _PROVENANCE_LINE in ln]
    assert line == [
        f"  {_PROVENANCE_LINE} 2 advisory finding(s): "
        + "; ".join(_disp(f) for f in ["/a\nb is writable", "/c\x1b[31m is owned"])
    ], human.output
    assert "\x1b" not in human.output


def test_gateway_status_says_when_provenance_was_not_checked(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    seen = _stub_findings(monkeypatch, ["must not be reported"])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: False)

    code, document = _gateway_json(["status"], config)
    human = _gateway_human(["status"], config)

    assert code == 0, document
    assert "provenance_warnings" in document
    assert document["provenance_warnings"] is None
    assert seen == []
    assert f"  {_PROVENANCE_LINE} not checked on Windows" in human.output.splitlines()


@pytest.mark.skipif(sys.platform != "win32", reason="the unpatched Windows decision")
def test_gateway_status_does_not_check_provenance_on_windows(tmp_path):
    config, _ = _gateway_file(tmp_path)

    code, document = _gateway_json(["status"], config)

    assert code == 0, document
    assert "provenance_warnings" in document
    assert document["provenance_warnings"] is None


@pytest.mark.parametrize("breakage", ["profile_mismatch", "unparseable"])
def test_gateway_status_checks_provenance_of_an_invalid_regular_bundle(
    tmp_path, monkeypatch, breakage
):
    config, bundle = _gateway_file(tmp_path)
    if breakage == "profile_mismatch":
        data = json.loads(config.read_text())
        data["toolgraph"]["query_profile"] = "review"
        config.write_text(json.dumps(data))
        expected_error = "toolgraph.query_profile must match exposure.profile in bundle mode"
    else:
        bundle.write_text("{not json")
        expected_error = "bundle is not valid UTF-8 JSON: "
    _stub_findings(monkeypatch, ["/x is writable by group/other (mode 0777)"])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: True)

    code, document = _gateway_json(["status"], config)

    assert code == 0, document
    assert document["valid"] is False
    assert document["error"].startswith(expected_error), document["error"]
    assert "provenance_warnings" in document
    assert document["provenance_warnings"] == ["/x is writable by group/other (mode 0777)"]


@pytest.mark.parametrize("target", ["missing", "directory", "disabled", "stdio"])
def test_gateway_status_omits_provenance_without_a_regular_bundle_file(
    tmp_path, monkeypatch, target
):
    config, bundle = _gateway_file(tmp_path)
    data = json.loads(config.read_text())
    if target == "missing":
        bundle.unlink()
    elif target == "directory":
        bundle.unlink()
        bundle.mkdir()
    elif target == "disabled":
        data["toolgraph"]["enabled"] = False
    else:
        # A regular file is still configured, but the policy is not read from it.
        data["toolgraph"]["source"] = "stdio"
    config.write_text(json.dumps(data))
    seen = _stub_findings(monkeypatch, ["/x is writable by group/other (mode 0777)"])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: True)

    code, document = _gateway_json(["status"], config)
    human = _gateway_human(["status"], config)

    assert code == 0, document
    assert "provenance_warnings" not in document
    assert seen == []
    assert _PROVENANCE_LINE not in human.output
    if target in ("disabled", "stdio"):
        assert "valid" not in document
    else:
        # The existing verdict is untouched by the omission.
        assert document["valid"] is False
        assert document["error"].startswith(f"cannot read policy bundle {bundle}: "), document
    # Positive control: with a regular bundle file in enabled bundle mode the
    # same config does report it, so the omission above is the gate's doing.
    if bundle.is_dir():
        bundle.rmdir()
    if not bundle.exists():
        bundle.write_text("{}")
    data["toolgraph"]["enabled"] = True
    data["toolgraph"]["source"] = "bundle"
    config.write_text(json.dumps(data))
    assert "provenance_warnings" in _gateway_json(["status"], config)[1]


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges there")
def test_gateway_status_checks_provenance_through_a_symlink_to_a_regular_bundle(
    tmp_path, monkeypatch
):
    config, bundle = _gateway_file(tmp_path)
    link = tmp_path / "current-bundle.json"
    link.symlink_to(bundle)
    data = json.loads(config.read_text())
    data["toolgraph"]["bundle_path"] = str(link)
    config.write_text(json.dumps(data))
    seen = _stub_findings(monkeypatch, [])
    monkeypatch.setattr(proxy_cli, "_provenance_checked", lambda: True)

    code, document = _gateway_json(["status"], config)

    assert code == 0, document
    assert document["valid"] is True
    assert document["provenance_warnings"] == []
    # The configured path is what gets inspected: the advisory itself walks the
    # link, so it can report a link someone else could re-point.
    assert seen == [link]


def test_gateway_explain_says_a_disabled_toolgraph_does_not_apply(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__ENABLED", "false")

    code, document = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 0, document
    assert document["decision"] == "eligible"
    assert document["toolgraph_enabled"] is False

    plain = _gateway_human(["explain", "graph-srv::read"], config)
    assert plain.exit_code == 0, plain.output
    assert "  not applied: toolgraph.enabled is false" in plain.output
    assert "  environment overrides: toolgraph.enabled" in plain.output


def test_gateway_commands_report_a_proxy_disabled_by_env(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(_GATEWAY_ENV + "ENABLED", "false")

    for argv in (["status"], ["explain", "graph-srv::read"]):
        code, document = _gateway_json(argv, config)
        assert code == 0, document
        assert document["env_overrides"] == ["enabled"]
        assert document["proxy_enabled"] is False

    human = _gateway_human(["status"], config)
    assert human.exit_code == 0, human.output
    assert "Gateway policy: enabled (bundle); proxy disabled" in human.output
    assert "  validated: graph generation 7" in human.output
    assert "  active:" not in human.output
    plain = _gateway_human(["explain", "graph-srv::read"], config)
    assert plain.exit_code == 0, plain.output
    assert "  not applied: enabled is false" in plain.output


def test_gateway_commands_survive_a_bundle_path_that_cannot_expand(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    raw = "~nosuchuser-1583/policy.json"
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", raw)
    real_expanduser = Path.expanduser

    def expanduser(self):
        # Injected rather than relying on an absent account, so the case runs
        # the same on every platform.
        if str(self).startswith("~nosuchuser-1583"):
            raise RuntimeError("Could not determine home directory.")
        return real_expanduser(self)

    monkeypatch.setattr(Path, "expanduser", expanduser)

    shown = str(Path(raw))  # the platform's separator, as the commands print it
    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["valid"] is False
    assert status["bundle_path"] == shown
    assert "RuntimeError" in status["error"]

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 1
    assert explain["error"] == "bundle_unreadable"
    assert explain["bundle_path"] == shown


@pytest.mark.parametrize(
    "bundle_path",
    # A NUL in a later segment reaches stat(); one in the ``~user`` segment
    # makes expanduser() itself raise — ValueError on POSIX, possibly
    # RuntimeError on Windows. Either is the barrier's "cannot resolve".
    ["pol\u0000icy.json", "~root\u0000/policy.json"],
    ids=["nul-in-name", "nul-in-user"],
)
def test_gateway_commands_survive_a_bundle_path_with_a_nul(tmp_path, monkeypatch, bundle_path):
    config, _ = _gateway_file(tmp_path)
    # json.dumps writes the NUL as the escape ``\u0000``, so the variable
    # itself holds none; settings decodes it into the path.
    monkeypatch.setenv(
        "MEMTOMEM_STM_PROXY", json.dumps({"toolgraph": {"bundle_path": bundle_path}})
    )

    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["valid"] is False
    assert status["error"].startswith("cannot resolve policy bundle path ")

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 1
    assert explain["error"] == "bundle_unreadable"


def test_gateway_commands_reject_a_bundle_the_runtime_cannot_stat(tmp_path, monkeypatch):
    # The runtime rejects on a failed stat() even if a read would succeed.
    config, bundle = _gateway_file(tmp_path)
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == bundle:
            raise PermissionError(13, "Permission denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)

    code, status = _gateway_json(["status"], config)
    assert code == 0, status
    assert status["valid"] is False
    assert status["error"].startswith(f"cannot read policy bundle {bundle}: ")

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)
    assert code == 1
    assert explain["error"] == "bundle_unreadable"
    assert explain["bundle_path"] == str(bundle)


@pytest.mark.parametrize("argv", [["status"], ["explain", "graph-srv::read"]])
def test_gateway_commands_fail_cleanly_on_a_too_deep_env_value(tmp_path, monkeypatch, argv):
    # Injected at the overlay instead of a real 200K-character payload, which
    # would exceed the Windows environment-variable limit.
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv("MEMTOMEM_STM_PROXY", "{}")

    def too_deep(*_args, **_kwargs):
        raise RecursionError("injected decoder recursion limit")

    monkeypatch.setattr(proxy_config_mod, "collect_proxy_env_overrides", too_deep)

    code, document = _gateway_json(argv, config)

    assert code == 1
    assert document["error"] == "config_invalid"
    assert document["message"] == (
        "runtime configuration invalid — the server cannot start: "
        "a MEMTOMEM_STM_* value is nested too deeply to parse"
    )
    assert document["path"] == str(config.resolve())


@pytest.mark.parametrize(
    ("action", "argv"),
    [("gateway-status", ["status"]), ("gateway-explain", ["explain", "graph-srv::read"])],
)
def test_gateway_commands_report_a_config_unreadable_on_the_second_read(
    tmp_path, monkeypatch, action, argv
):
    # ``_load`` reads the file first (``read_regular_text``); the startup-shaped
    # read is the shared loader's, through ``read_regular_file_with_stat`` (#1638).
    config, _ = _gateway_file(tmp_path)
    real_read_text = proxy_cli.read_regular_text
    real_read_regular = proxy_config_mod.read_regular_file_with_stat
    reads = {"cli": 0, "loader": 0}

    def count_cli_read(target, *args, **kwargs):
        if target == config.resolve():
            reads["cli"] += 1
        return real_read_text(target, *args, **kwargs)

    def read_regular(path):
        if path.resolve() == config.resolve():
            reads["loader"] += 1
            raise PermissionError(13, "secret-1583 denied")
        return real_read_regular(path)

    monkeypatch.setattr(proxy_cli, "read_regular_text", count_cli_read)
    monkeypatch.setattr(proxy_config_mod, "read_regular_file_with_stat", read_regular)

    result = CliRunner().invoke(cli, ["gateway", *argv, "--config", str(config), "--json"])

    assert reads == {"cli": 1, "loader": 1}
    assert result.exit_code == 1
    document = json.loads(result.stdout)
    assert document["action"] == action
    assert document["error"] == "config_unreadable"
    assert document["path"] == str(config.resolve())
    assert "secret-1583" not in result.stdout and "secret-1583" not in result.stderr


@pytest.mark.parametrize(
    ("action", "argv"),
    [("gateway-status", ["status"]), ("gateway-explain", ["explain", "graph-srv::read"])],
)
def test_gateway_commands_report_a_config_unreadable_on_the_second_probe(
    tmp_path, monkeypatch, action, argv
):
    # The startup-shaped read examines the path before reading it (#1638); a
    # path that cannot be examined must still yield the one document. The
    # CLI's own read examines it first (#1654), so the failure is injected
    # into the second examination: the runtime read's.
    config, _ = _gateway_file(tmp_path)
    real_examine = proxy_config_mod._examine_config_path
    probes = {"count": 0}

    def examine(expanded):
        present, error = real_examine(expanded)
        if present and expanded.resolve() == config.resolve():
            probes["count"] += 1
            if probes["count"] == 2:
                return False, PermissionError(13, "secret-1583 denied")
        return present, error

    monkeypatch.setattr(proxy_config_mod, "_examine_config_path", examine)

    result = CliRunner().invoke(cli, ["gateway", *argv, "--config", str(config), "--json"])

    assert probes["count"] == 2
    assert result.exit_code == 1
    document = json.loads(result.stdout)
    assert document["action"] == action
    assert document["error"] == "config_unreadable"
    assert document["message"] == "config could not be read (PermissionError)"
    assert document["path"] == str(config.resolve())
    assert "secret-1583" not in result.stdout and "secret-1583" not in result.stderr


def test_gateway_explain_keeps_bundle_invalid_for_a_too_deep_bundle(tmp_path):
    config, bundle = _gateway_file(tmp_path)
    bundle.write_bytes(b"[" * 100_000 + b"]" * 100_000)

    code, explain = _gateway_json(["explain", "graph-srv::read"], config)

    assert code == 1
    assert explain["error"] == "bundle_invalid"


def test_gateway_env_overrides_name_declared_fields_only(tmp_path, monkeypatch):
    config, _ = _gateway_file(tmp_path)
    monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__SERVER_NAME_MAP", json.dumps({"srv": "x1583"}))

    code, document = _gateway_json(["status"], config)
    assert code == 0, document
    assert document["env_overrides"] == ["toolgraph.server_name_map"]

    monkeypatch.delenv(_GATEWAY_ENV + "TOOLGRAPH__SERVER_NAME_MAP")
    monkeypatch.setenv("MEMTOMEM_STM_PROXY", json.dumps({"toolgraph": {"enabeld": True}}))
    code, document = _gateway_json(["status"], config)
    assert code == 0, document
    assert document["env_overrides"] == []


def _first_lookup_after(read, lookups: list[str]):
    """Run *read*, then forget the ``~user`` lookups it made (config validation's)."""

    def wrapped(*args, **kwargs):
        result = read(*args, **kwargs)
        lookups.clear()
        return result

    return wrapped


class TestGatewayModeUnderEnvironment:
    """``gateway mode --apply`` reports on the config the server would start (#1592)."""

    OVERRIDE = "Warning: the environment sets "
    REFUSE = "strict mode will refuse to start"
    NO_BUNDLE = "no usable policy bundle file at "
    MISMATCH = "toolgraph.query_profile does not match exposure.profile"
    UNCHECKED = "Warning: could not check what the server would start with ("
    DISABLED = "(once the proxy is enabled; `enabled` is false now)"
    PUBLISH = "publish a matching bundle to "
    APPLIED = "Applied gateway mode 'strict'.\n"
    UNEXPANDABLE = "Warning: cannot resolve policy bundle path "
    NOT_ADOPTED = (
        "so the policy bundle is not adopted: a server starting with this config and environment"
    )
    RUNS_WITHOUT = (
        " runs without a Toolgraph bundle policy, and a running one that reloads into the same "
        "mismatch keeps its previous bundle snapshot only if it has one."
    )

    @staticmethod
    def _run(config: Path, profile: str = "strict", *extra: str, apply: bool = True):
        argv = ["gateway", "mode", profile, "--config", str(config), *extra]
        result = CliRunner().invoke(cli, [*argv, "--apply"] if apply else argv)
        assert result.exit_code == 0, result.output
        return result

    @staticmethod
    def _saved_profile(config: Path) -> str:
        return json.loads(config.read_text())["exposure"]["profile"]

    @staticmethod
    def _store_review(config: Path) -> None:
        """Start from another profile, so a strict apply is visible in the file."""
        data = json.loads(config.read_text())
        data["exposure"]["profile"] = "review"
        data["toolgraph"]["query_profile"] = "review"
        config.write_text(json.dumps(data))

    def test_without_env_the_publish_line_stays_and_nothing_is_added(self, tmp_path):
        config, bundle = _gateway_file(tmp_path)

        output = self._run(config).output

        assert f"{self.PUBLISH}{bundle}." in output
        assert "Warning" not in output

    def test_an_env_field_mode_does_not_write_is_not_reported(self, tmp_path, monkeypatch):
        config, bundle = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__AGENT_ID", "someone-else")

        output = self._run(config).output

        assert f"{self.PUBLISH}{bundle}." in output
        assert self.OVERRIDE not in output

    def test_a_missing_env_bundle_is_refused_though_the_written_one_exists(
        self, tmp_path, monkeypatch
    ):
        config, _ = _gateway_file(tmp_path)
        env_bundle = tmp_path / "env-missing.json"
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(env_bundle))

        output = self._run(config).output

        assert f"{self.OVERRIDE}toolgraph.bundle_path," in output
        assert f"{self.NO_BUNDLE}{env_bundle}; {self.REFUSE}" in output
        assert self.APPLIED in output
        assert self.DISABLED not in output

    def test_a_present_env_bundle_silences_the_written_one_being_missing(
        self, tmp_path, monkeypatch
    ):
        config, bundle = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(bundle))

        output = self._run(config, "strict", "--bundle", str(tmp_path / "absent.json")).output

        assert f"{self.OVERRIDE}toolgraph.bundle_path," in output
        assert self.REFUSE not in output
        assert self.PUBLISH not in output

    def test_an_env_review_profile_is_named_and_predicts_no_refusal(self, tmp_path, monkeypatch):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "review")

        output = self._run(config).output

        assert f"{self.OVERRIDE}exposure.profile," in output
        assert self.REFUSE not in output
        assert self.PUBLISH not in output
        assert self._saved_profile(config) == "strict"

    def test_an_env_strict_profile_is_a_mismatch_after_applying_review(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "strict")

        output = self._run(config, "review").output

        assert f"{self.MISMATCH}; {self.REFUSE}" in output
        assert self.NO_BUNDLE not in output

    def test_a_missing_bundle_and_a_mismatch_are_both_reported(self, tmp_path, monkeypatch):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "strict")

        output = self._run(config, "review").output

        assert self.NO_BUNDLE in output
        assert self.MISMATCH in output

    def test_an_env_query_profile_is_a_mismatch(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__QUERY_PROFILE", "review")

        output = self._run(config).output

        assert f"{self.OVERRIDE}toolgraph.query_profile," in output
        assert self.MISMATCH in output

    @pytest.mark.parametrize(
        ("name", "value", "field"),
        [
            ("TOOLGRAPH__ENABLED", "false", "toolgraph.enabled"),
            ("TOOLGRAPH__SOURCE", "stdio", "toolgraph.source"),
        ],
    )
    def test_bundle_policy_switched_off_by_env_predicts_no_refusal(
        self, tmp_path, monkeypatch, name, value, field
    ):
        config, _ = _gateway_file(tmp_path)
        env_bundle = tmp_path / "env-unused.json"
        monkeypatch.setenv(_GATEWAY_ENV + name, value)
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(env_bundle))

        output = self._run(config).output

        assert field in output
        assert self.OVERRIDE in output
        assert self.REFUSE not in output
        assert self.PUBLISH not in output
        assert "env-unused" not in output

    @pytest.mark.parametrize("how", ["env", "file"])
    def test_a_disabled_proxy_qualifies_the_refusal(self, tmp_path, monkeypatch, how):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        if how == "env":
            monkeypatch.setenv(_GATEWAY_ENV + "ENABLED", "false")
        else:
            data = json.loads(config.read_text())
            del data["enabled"]
            config.write_text(json.dumps(data))

        output = self._run(config).output

        assert f"{self.REFUSE} with this config and environment {self.DISABLED}." in output

    def test_an_env_value_equal_to_the_written_one_is_still_named(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "strict")

        output = self._run(config).output

        assert f"{self.OVERRIDE}exposure.profile," in output
        assert self.REFUSE not in output

    def test_a_whole_block_env_value_names_its_fields(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(
            "MEMTOMEM_STM_PROXY",
            json.dumps({"exposure": {"profile": "review"}, "toolgraph": {"enabled": False}}),
        )

        output = self._run(config).output

        assert f"{self.OVERRIDE}exposure.profile, toolgraph.enabled," in output

    def test_apply_writes_its_own_values_not_the_environments(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        requested = str(tmp_path / "requested.json")
        for key, value in {
            "EXPOSURE__PROFILE": "explore",
            "TOOLGRAPH__ENABLED": "false",
            "TOOLGRAPH__SOURCE": "stdio",
            "TOOLGRAPH__BUNDLE_PATH": str(tmp_path / "from-env.json"),
            "TOOLGRAPH__QUERY_PROFILE": "review",
        }.items():
            monkeypatch.setenv(_GATEWAY_ENV + key, value)

        output = self._run(config, "strict", "--bundle", requested).output

        assert self.APPLIED in output
        saved = json.loads(config.read_text())
        assert saved["exposure"]["profile"] == "strict"
        assert saved["toolgraph"] == {
            "enabled": True,
            "source": "bundle",
            "bundle_path": requested,
            "agent_id": "stm-proxy",
            "query_profile": "strict",
        }

    def test_preview_stdout_is_unchanged_under_an_override(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        before = self._run(config, apply=False)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "review")

        after = self._run(config, apply=False)

        assert after.stdout == before.stdout
        assert before.stderr == ""
        # The warning itself is pinned by TestGatewayModePreviewUnderEnvironment (#1614).
        assert after.stderr.startswith(f"{self.OVERRIDE}exposure.profile, which this command")

    def test_an_env_the_server_cannot_start_with_is_reported_not_checked(
        self, tmp_path, monkeypatch
    ):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "bogus-1592")

        output = self._run(config, "review").output

        assert f"{self.UNCHECKED}runtime configuration invalid" in output
        assert "environment overrides and the policy bundle were not checked." in output
        assert "bogus-1592" not in output
        assert self.REFUSE not in output
        assert self.PUBLISH not in output
        assert self._saved_profile(config) == "review"

    def test_a_rejected_bare_block_refuses_the_apply(self, tmp_path, monkeypatch):
        # A rejected bare block is refused before the write, even with --config
        # (#1596); the command no longer writes and then reports it unchecked.
        config, _ = _gateway_file(tmp_path)
        before = config.read_bytes()
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", "[]")

        argv = ["gateway", "mode", "review", "--config", str(config), "--apply"]
        result = CliRunner().invoke(cli, argv)

        assert result.exit_code == 1, result.output
        assert "the proxy block was rejected and nothing was written" in result.output
        assert config.read_bytes() == before

    def test_a_failing_file_merge_is_reported_not_checked(self, tmp_path, monkeypatch):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        data = json.loads(config.read_text())
        data["upstream_servers"] = {"a": {"command": "echo", "prefix": "dup1592"}}
        config.write_text(json.dumps(data))
        self._store_review(config)
        monkeypatch.setenv(
            _GATEWAY_ENV + "UPSTREAM_SERVERS__B",
            json.dumps({"command": "echo", "prefix": "dup1592"}),
        )

        output = self._run(config).output

        assert f"{self.UNCHECKED}invalid proxy config: " in output
        assert "dup1592" not in output
        assert self.REFUSE not in output
        assert self.APPLIED in output
        assert self._saved_profile(config) == "strict"

    def test_a_reader_that_raises_does_not_fail_the_applied_write(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)

        def boom(*_args, **_kwargs):
            raise RuntimeError("secret-1592")

        monkeypatch.setattr(proxy_cli, "_runtime_proxy_read", boom)

        output = self._run(config, "review").output

        assert f"{self.UNCHECKED}RuntimeError)" in output
        assert "secret-1592" not in output
        assert self._saved_profile(config) == "review"

    @pytest.mark.parametrize(
        ("error", "kind", "detail"),
        [
            ("PermissionError", "unreadable", "config could not be read (PermissionError)"),
            (None, None, "the config file was not found on reread"),
        ],
    )
    def test_a_file_fallback_is_reported_not_checked(
        self, tmp_path, monkeypatch, error, kind, detail
    ):
        config, bundle = _gateway_file(tmp_path)
        bundle.unlink()
        self._store_review(config)
        # A fallback the strict check refuses: if the command ran that check on
        # it and printed the warnings, "no refusal" below would fail.
        fallback_config = ProxyConfig.model_validate(
            {
                "enabled": True,
                "exposure": {"profile": "strict"},
                "toolgraph": {
                    "enabled": True,
                    "source": "bundle",
                    "bundle_path": str(tmp_path / "fallback-missing.json"),
                    "query_profile": "strict",
                },
            }
        )
        warnings = proxy_cli._gateway_mode_check(fallback_config).warnings
        assert any(self.REFUSE in warning for warning in warnings)
        fallback = proxy_cli._RuntimeProxyRead(
            fallback_config, error, frozenset(), file_fallback=True, error_kind=kind
        )
        monkeypatch.setattr(proxy_cli, "_runtime_proxy_read", lambda *_a, **_k: fallback)

        output = self._run(config).output

        assert f"{self.UNCHECKED}{detail})" in output
        assert self.REFUSE not in output
        assert self.APPLIED in output
        assert self._saved_profile(config) == "strict"

    def test_a_control_character_in_an_env_bundle_path_is_escaped(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        # BEL, not ESC: Click strips ANSI sequences from captured output, which
        # would hide an unescaped path.
        env_bundle = str(tmp_path / "bel\x07.json")
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", env_bundle)

        output = self._run(config).output

        assert _disp(env_bundle) != env_bundle
        assert f"{self.NO_BUNDLE}{_disp(env_bundle)}; " in output
        assert "\x07" not in output

    @pytest.mark.parametrize("how", ["env", "flag"])
    def test_a_bundle_path_that_cannot_expand_is_not_a_traceback(self, tmp_path, monkeypatch, how):
        config, _ = _gateway_file(tmp_path)
        raw = "~nosuchuser-1592/policy.json"
        real_expanduser = Path.expanduser

        def expanduser(self):
            if str(self).startswith("~nosuchuser-1592"):
                raise RuntimeError("Could not determine home directory.")
            return real_expanduser(self)

        monkeypatch.setattr(Path, "expanduser", expanduser)
        extra: tuple[str, ...] = ()
        if how == "env":
            monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", raw)
        else:
            extra = ("--bundle", raw)

        output = self._run(config, "strict", *extra).output

        # The refusal is the one line naming the path: no publish target that
        # cannot exist, and no second warning about the same path (#1607).
        assert f"{self.NO_BUNDLE}{Path(raw)}; {self.REFUSE}" in output
        assert self.APPLIED in output
        assert self.PUBLISH not in output
        assert self.UNEXPANDABLE not in output

    @staticmethod
    def _stat_spy(monkeypatch, target: Path) -> list[object]:
        """Record every ``os.stat`` of *target* (``Path.stat``, ``isfile`` and ``isdir`` too)."""
        calls: list[object] = []
        real_stat = os.stat

        def spy(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(target):
                calls.append(path)
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", spy)
        return calls

    @staticmethod
    def _unexpandable(monkeypatch, prefix: str) -> None:
        real_expanduser = Path.expanduser

        def expanduser(self):
            if str(self).startswith(prefix):
                raise RuntimeError("Could not determine home directory.")
            return real_expanduser(self)

        monkeypatch.setattr(Path, "expanduser", expanduser)

    @pytest.mark.parametrize(
        ("profile", "name", "value"),
        [
            ("review", "EXPOSURE__PROFILE", "explore"),
            ("explore", "EXPOSURE__PROFILE", "review"),
            ("review", "TOOLGRAPH__QUERY_PROFILE", "explore"),
        ],
    )
    def test_a_non_strict_mismatch_is_reported_without_a_stat(
        self, tmp_path, monkeypatch, profile, name, value
    ):
        config, bundle = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + name, value)
        stats = self._stat_spy(monkeypatch, bundle)

        output = self._run(config, profile).output

        assert f"{self.OVERRIDE}{name.lower().replace('__', '.')}," in output
        assert f"Warning: {self.MISMATCH}, {self.NOT_ADOPTED}{self.RUNS_WITHOUT}" in output
        assert self.REFUSE not in output
        # The mismatch alone decides the outcome; the file is never probed.
        assert stats == []

    def test_a_non_strict_mismatch_qualifies_only_its_startup_clause(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "explore")
        monkeypatch.setenv(_GATEWAY_ENV + "ENABLED", "false")

        output = self._run(config, "review").output

        assert (
            f"{self.NOT_ADOPTED[: -len(' and environment')]} and environment "
            f"{self.DISABLED}{self.RUNS_WITHOUT}"
        ) in output

    @pytest.mark.parametrize(
        ("name", "value"), [("TOOLGRAPH__ENABLED", "false"), ("TOOLGRAPH__SOURCE", "stdio")]
    )
    def test_a_non_strict_mismatch_without_bundle_policy_is_not_reported(
        self, tmp_path, monkeypatch, name, value
    ):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "explore")
        monkeypatch.setenv(_GATEWAY_ENV + name, value)

        output = self._run(config, "review").output

        assert f"{self.OVERRIDE}exposure.profile," in output
        assert self.MISMATCH not in output

    def test_a_review_publish_target_is_shown_without_a_stat(self, tmp_path, monkeypatch):
        config, bundle = _gateway_file(tmp_path)
        stats = self._stat_spy(monkeypatch, bundle)

        output = self._run(config, "review").output

        assert f"{self.PUBLISH}{bundle}." in output
        assert "Warning" not in output
        assert stats == []

    def test_a_review_bundle_path_that_cannot_expand_names_no_publish_target(
        self, tmp_path, monkeypatch
    ):
        config, _ = _gateway_file(tmp_path)
        raw = "~nosuchuser-1607/policy.json"
        self._unexpandable(monkeypatch, "~nosuchuser-1607")

        output = self._run(config, "review", "--bundle", raw).output

        assert "Applied gateway mode 'review'.\n" in output
        assert self.PUBLISH not in output
        assert output.count(self.UNEXPANDABLE) == 1
        assert f"{self.UNEXPANDABLE}{Path(raw)}: RuntimeError; no publish target is named." in (
            output
        )

    def test_strict_probes_and_shows_one_expansion_of_the_path(self, tmp_path, monkeypatch):
        """A ``~user`` lookup that fails once must not leave a publish target (#1607).

        The probe and the ``Applied`` line share one expansion, so the
        refusal and the publish target cannot name two different paths.
        """
        config, _ = _gateway_file(tmp_path)
        raw = "~flaky-1607/policy.json"
        real_expanduser = Path.expanduser
        lookups: list[str] = []

        def expanduser(self):
            if str(self).startswith("~flaky-1607"):
                lookups.append(str(self))
                if len(lookups) == 1:
                    raise RuntimeError("Could not determine home directory.")
                return Path(str(tmp_path / "home") + str(self)[len("~flaky-1607") :])
            return real_expanduser(self)

        monkeypatch.setattr(Path, "expanduser", expanduser)
        data = json.loads(config.read_text())
        data["toolgraph"]["bundle_path"] = raw
        config.write_text(json.dumps(data))
        monkeypatch.setattr(
            proxy_cli,
            "_runtime_proxy_read",
            _first_lookup_after(proxy_cli._runtime_proxy_read, lookups),
        )

        output = self._run(config).output

        assert f"{self.NO_BUNDLE}{Path(raw)}; {self.REFUSE}" in output
        assert self.PUBLISH not in output
        assert len(lookups) == 1

    def test_an_override_prints_before_the_strict_bundle_probe(self, tmp_path, monkeypatch):
        """A slow strict probe must not hold back lines that do not depend on it (#1607)."""
        config, _ = _gateway_file(tmp_path)
        env_bundle = tmp_path / "env-bundle.json"
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(env_bundle))
        events: list[str] = []
        real_stat, real_echo = os.stat, proxy_cli.click.echo

        def stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(env_bundle):
                events.append("probe")
            return real_stat(path, *args, **kwargs)

        def echo(message=None, *args, **kwargs):
            # Styled when colour is on, so match by content, not prefix.
            text = str(message)
            events.append(
                "Applied" if "Applied" in text else "Warning:" if "Warning:" in text else ""
            )
            return real_echo(message, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)
        monkeypatch.setattr(proxy_cli.click, "echo", echo)

        output = self._run(config).output

        assert f"{self.NO_BUNDLE}{env_bundle}; {self.REFUSE}" in output
        assert events.index("probe") > events.index("Applied")
        assert events.index("probe") > events.index("Warning:")

    def test_a_directory_at_the_strict_bundle_path_is_named_as_one(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        directory = tmp_path / "bundle-dir"
        directory.mkdir()
        # From the file, not ``--bundle``: Click's own ``Path`` conversion
        # stats argv before the command runs, outside the write lock.
        data = json.loads(config.read_text())
        data["toolgraph"]["bundle_path"] = str(directory)
        config.write_text(json.dumps(data))
        stats = self._stat_spy(monkeypatch, directory)

        output = self._run(config).output

        assert (
            f"Warning: {directory} is a directory; toolgraph.bundle_path must name a policy "
            f"bundle file; {self.REFUSE}"
        ) in output
        assert self.NO_BUNDLE not in output
        assert self.PUBLISH not in output
        assert self.APPLIED in output
        # One probe classifies the path; no second ``isfile``/``isdir`` stat.
        assert len(stats) == 1


class TestGatewayModePreviewUnderEnvironment:
    """The ``gateway mode`` preview names the fields the environment sets (#1614)."""

    OVERRIDE = re.compile(
        r"^Warning: the environment sets (?P<fields>.+?), which this command shows or writes; "
        r"the environment takes precedence over the config file for them, and this preview "
        r"does not validate the result\. Run `mms gateway status` with the same --config to "
        r"inspect the current configuration\.$",
        re.MULTILINE,
    )

    @staticmethod
    def _preview(config: Path | None, profile: str = "strict"):
        argv = ["gateway", "mode", profile]
        if config is not None:
            argv += ["--config", str(config)]
        result = CliRunner().invoke(cli, argv)
        assert result.exit_code == 0, result.output
        return result

    @staticmethod
    def _previewed(result) -> dict:
        document, footer, tail = result.stdout.rsplit("\n", 2)
        assert (footer, tail) == ("Preview only. Re-run with --apply to write the config.", "")
        return json.loads(document)

    def _fields(self, result) -> list[str]:
        matches = self.OVERRIDE.findall(result.stderr)
        assert len(matches) == 1, result.stderr
        return matches[0].split(", ")

    def test_the_issue_case_names_both_fields_and_leaves_stdout_and_file_alone(
        self, tmp_path, monkeypatch
    ):
        config, bundle = _gateway_file(tmp_path)
        # File values unlike the proposed ones, so a preview echoing the file fails.
        data = json.loads(config.read_text())
        data["exposure"]["profile"] = "review"
        data["toolgraph"].update({"enabled": False, "source": "stdio"})
        config.write_text(json.dumps(data))
        before_bytes = config.read_bytes()
        baseline = self._preview(config).stdout
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "explore")
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", "/nonexistent/env.json")

        result = self._preview(config)

        assert self._fields(result) == ["exposure.profile", "toolgraph.bundle_path"]
        assert result.stdout == baseline
        assert self._previewed(result) == {
            "enabled": True,
            "source": "bundle",
            "profile": "strict",
            "agent": "stm-proxy",
            "bundle_path": str(bundle),
        }
        assert config.read_bytes() == before_bytes

    def test_without_env_nothing_is_added(self, tmp_path):
        config, _ = _gateway_file(tmp_path)

        result = self._preview(config)

        assert result.stderr == ""
        assert (
            self._previewed(result)["bundle_path"]
            == json.loads(config.read_text())["toolgraph"]["bundle_path"]
        )

    def test_every_field_mode_shows_or_writes_is_named(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        for name, value in (
            ("EXPOSURE__PROFILE", "review"),
            ("TOOLGRAPH__AGENT_ID", "someone-else"),
            ("TOOLGRAPH__BUNDLE_PATH", str(tmp_path / "env.json")),
            ("TOOLGRAPH__ENABLED", "false"),
            ("TOOLGRAPH__QUERY_PROFILE", "review"),
            ("TOOLGRAPH__SOURCE", "file"),
        ):
            monkeypatch.setenv(_GATEWAY_ENV + name, value)

        assert self._fields(self._preview(config)) == [
            "exposure.profile",
            "toolgraph.agent_id",
            "toolgraph.bundle_path",
            "toolgraph.enabled",
            "toolgraph.query_profile",
            "toolgraph.source",
        ]

    def test_a_field_mode_neither_shows_nor_writes_is_not_named(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "ENABLED", "false")
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__SERVER_NAME_MAP", '{"a": "b"}')

        assert self._preview(config).stderr == ""

    def test_a_bare_payload_is_read_like_the_server_reads_it(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", json.dumps({"exposure": {"profile": "explore"}}))

        assert self._fields(self._preview(config)) == ["exposure.profile"]

    def test_an_invalid_env_value_is_named_without_a_startup_claim(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "bogus-1614")

        result = self._preview(config)

        assert self._fields(result) == ["exposure.profile"]
        assert "bogus-1614" not in result.output
        for claim in ("refuse", "cannot start", "would use"):
            assert claim not in result.stderr

    def test_the_config_is_read_once_and_never_read_back(self, tmp_path, monkeypatch):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "explore")
        loads: list[Path] = []
        real_load = proxy_cli._load

        def counting_load(path, *args, **kwargs):
            loads.append(path)
            return real_load(path, *args, **kwargs)

        def no_readback(*args, **kwargs):
            raise AssertionError("the preview must not read the config back")

        monkeypatch.setattr(proxy_cli, "_load", counting_load)
        monkeypatch.setattr(proxy_cli, "_runtime_proxy_read", no_readback)

        result = self._preview(config)

        assert self._fields(result) == ["exposure.profile"]
        assert loads == [config]

    def test_a_missing_config_file_is_previewed_and_not_created(self, tmp_path, monkeypatch):
        config = tmp_path / "absent.json"
        monkeypatch.setenv(_GATEWAY_ENV + "TOOLGRAPH__BUNDLE_PATH", str(tmp_path / "env.json"))

        result = self._preview(config)

        assert self._fields(result) == ["toolgraph.bundle_path"]
        assert self._previewed(result)["agent"] == "stm-proxy"
        assert not config.exists()

    def test_an_env_selected_config_is_the_one_previewed(self, tmp_path, monkeypatch):
        env_dir, flag_dir = tmp_path / "env", tmp_path / "flag"
        env_dir.mkdir()
        flag_dir.mkdir()
        env_config, _ = _gateway_file(env_dir, agent="env-agent")
        flag_config, _ = _gateway_file(flag_dir, agent="flag-agent")
        monkeypatch.setenv(_GATEWAY_ENV + "CONFIG_PATH", str(env_config))
        monkeypatch.setenv(_GATEWAY_ENV + "EXPOSURE__PROFILE", "explore")

        from_env = self._preview(None)
        from_flag = self._preview(flag_config)

        assert self._previewed(from_env)["agent"] == "env-agent"
        assert self._previewed(from_flag)["agent"] == "flag-agent"
        assert self._fields(from_env) == self._fields(from_flag) == ["exposure.profile"]

    @pytest.mark.parametrize(
        ("value", "logged"),
        [
            ("[]", "Ignoring non-object MEMTOMEM_STM_PROXY payload"),
            ("{bad", "Ignoring malformed MEMTOMEM_STM_PROXY payload"),
        ],
    )
    @pytest.mark.parametrize("with_flag", [True, False])
    def test_a_rejected_bare_payload_is_diagnosed_once(
        self, tmp_path, monkeypatch, caplog, value, logged, with_flag
    ):
        config, _ = _gateway_file(tmp_path)
        monkeypatch.setenv("MEMTOMEM_STM_PROXY", value)
        if not with_flag:
            default = tmp_path / "home" / ".memtomem" / "stm_proxy.json"
            default.parent.mkdir(parents=True)
            default.write_text(config.read_text())
            monkeypatch.setenv("HOME", str(tmp_path / "home"))
            monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))

        with caplog.at_level(logging.WARNING, logger="memtomem_stm.proxy.config"):
            result = self._preview(config if with_flag else None)

        records = [r for r in caplog.records if r.getMessage().startswith(logged)]
        stderr_rows = [row for row in result.stderr.splitlines() if row.startswith(logged)]
        assert len(records) + len(stderr_rows) == 1, (caplog.text, result.stderr)
        # Nothing of the preview's own: the collector's line is the only diagnostic,
        # and stdout is the preview object and its footer alone.
        assert [row for row in result.stderr.splitlines() if row not in stderr_rows] == []
        assert self._previewed(result)["profile"] == "strict"


class TestBindFailureDiagnostics:
    """A catalog-wide bind failure names its likely cause exactly once.

    The reject codes cannot carry this: ``_TOOLGRAPH_REASON_MAP`` maps a
    producer-declared ``DRIFTED``/``UNMAPPED`` reason onto the same code STM
    emits for a computed digest mismatch or a missing decision, so only the
    STM-computed branches may drive the diagnostic.
    """

    def test_all_unmapped_blames_server_name_map(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert "server_name_map" in caplog.text
        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] == "unmapped"
        assert status["bind_stats"] == {
            "catalog_total": 1,
            "stm_unmapped": 1,
            "stm_drifted": 0,
        }

    def test_all_drifted_blames_digest_or_stale_catalog(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        doc = _bundle(tool)
        doc["tools"][0]["tool_contract_digest"] = "c" * 64
        _write_bundle(bundle_path, doc)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert "digest algorithm" in caplog.text
        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] == "drifted"
        assert status["bind_stats"]["stm_drifted"] == 1

    def test_producer_declared_drift_is_not_an_stm_bind_failure(self, tmp_path, caplog):
        """Positive control: the SAME final reject code, no false warning."""
        manager, bundle_path, tool = _manager(tmp_path)
        doc = _bundle(tool, decision="rejected")
        doc["tools"][0]["reason"] = "DRIFTED"
        _write_bundle(bundle_path, doc)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        # The tool IS rejected, with the same code an STM-computed drift emits...
        assert manager._toolgraph_external_rejects[("srv", "read")] == REASON_TOOLGRAPH_DRIFTED
        # ...yet this is the producer's own verdict, so nothing is diagnosed.
        assert "digest algorithm" not in caplog.text
        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] is None
        assert status["bind_stats"] == {
            "catalog_total": 1,
            "stm_unmapped": 0,
            "stm_drifted": 0,
        }

    def test_producer_declared_unmapped_is_not_an_stm_bind_failure(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        doc = _bundle(tool, decision="rejected")
        doc["tools"][0]["reason"] = "UNMAPPED"
        _write_bundle(bundle_path, doc)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        assert manager._toolgraph_external_rejects[("srv", "read")] == REASON_TOOLGRAPH_UNMAPPED
        assert "server_name_map" not in caplog.text
        assert manager.get_toolgraph_status()["all_bind_failure"] is None

    def test_partial_failure_is_not_warned(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        other = _tool(name="write", description="Write data")
        manager._connections["srv"].tools = [tool, other]
        _write_bundle(bundle_path, _bundle(tool))  # only `read` is in the bundle
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        assert manager._toolgraph_external_rejects[("srv", "write")] == REASON_TOOLGRAPH_UNMAPPED
        assert "server_name_map" not in caplog.text
        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] is None
        assert status["bind_stats"] == {
            "catalog_total": 2,
            "stm_unmapped": 1,
            "stm_drifted": 0,
        }

    def test_mixed_total_failure_reports_both_counts(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        other = _tool(name="write", description="Write data")
        manager._connections["srv"].tools = [tool, other]
        doc = _bundle(tool)
        doc["tools"][0]["tool_contract_digest"] = "c" * 64  # read drifts, write unmapped
        _write_bundle(bundle_path, doc)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        assert "1 unmapped" in caplog.text and "1 drifted" in caplog.text
        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] == "mixed"

    def test_empty_catalog_is_not_a_bind_failure(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        manager._connections.clear()
        _write_bundle(bundle_path, _bundle(tool))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] is None
        assert status["bind_stats"]["catalog_total"] == 0

    def test_warning_is_once_per_episode_and_rearms_after_recovery(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool))

        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
            manager._refresh_toolgraph_bundle(force=True)
        assert caplog.text.count("server_name_map") == 1, "an episode must warn once"

        # Recover, then regress: the operator must hear about it again.
        caplog.clear()
        manager._config.toolgraph.server_name_map = {"srv": "graph-srv"}
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert manager.get_toolgraph_status()["all_bind_failure"] is None

        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert caplog.text.count("server_name_map") == 1, "a recurrence must warn again"

    def test_cause_shift_within_an_episode_does_not_rewarn(self, tmp_path, caplog):
        """The episode is "the whole catalog is failing", not a given cause."""
        manager, bundle_path, tool = _manager(tmp_path)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert manager.get_toolgraph_status()["all_bind_failure"] == "unmapped"

        # Still totally failing, but now partly by drift: same episode.
        caplog.clear()
        manager._config.toolgraph.server_name_map = {"srv": "graph-srv"}
        other = _tool(name="write", description="Write data")
        manager._connections["srv"].tools = [tool, other]
        doc = _bundle(tool)
        doc["tools"][0]["tool_contract_digest"] = "c" * 64
        _write_bundle(bundle_path, doc)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] == "mixed", "the reported cause still tracks reality"
        assert "Toolgraph" not in caplog.text, "but the same episode must not warn twice"

    @pytest.mark.asyncio
    async def test_restart_drops_the_previous_catalogs_diagnostic(self, tmp_path, caplog):
        """stop() → start() bypasses the double-start guard; state must still reset."""
        manager, bundle_path, tool = _manager(tmp_path)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert manager.get_toolgraph_status()["all_bind_failure"] == "unmapped"

        # A restart whose bundle is invalid degrades before binding anything:
        # reporting the dead catalog's stats would misdirect the operator.
        manager._config.exposure.profile = ExposureProfile.REVIEW
        manager._config.toolgraph.query_profile = "review"
        manager._config.upstream_servers = {}
        bundle_path.write_bytes(b"{ not json")
        with caplog.at_level("WARNING"):
            await manager.start()

        status = manager.get_toolgraph_status()
        assert status["all_bind_failure"] is None
        assert status["bind_stats"] == {}


class TestBindFailureHealthRendering:
    """`stm_proxy_health` must actually carry the diagnostic to the operator."""

    def _status(self, **over):
        status = {
            "enabled": True,
            "degraded": False,
            "degraded_reason": None,
            "withholding_all": None,
            "graph_generation": 7,
            "from_cache": False,
            "external_reject_count": 2,
            "risk_penalty_count": 0,
            "source": "bundle",
            "graph_instance_id": "graph-1",
            "bundle_digest": "d" * 64,
            "would_block_calls": 0,
            "using_last_known_good": False,
            "bind_stats": {"catalog_total": 2, "stm_unmapped": 2, "stm_drifted": 0},
            "all_bind_failure": "unmapped",
        }
        status.update(over)
        return status

    def test_all_unmapped_names_server_name_map(self):
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(_toolgraph_health_lines(self._status()))
        assert "ALL 2 live tool(s) failed to bind" in text
        assert "toolgraph.server_name_map" in text

    def test_all_drifted_names_the_digest_mismatch(self):
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(
            _toolgraph_health_lines(
                self._status(
                    all_bind_failure="drifted",
                    bind_stats={"catalog_total": 2, "stm_unmapped": 0, "stm_drifted": 2},
                )
            )
        )
        assert "digest algorithm" in text

    def test_mixed_failure_reports_both_counts(self):
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(
            _toolgraph_health_lines(
                self._status(
                    all_bind_failure="mixed",
                    bind_stats={"catalog_total": 3, "stm_unmapped": 1, "stm_drifted": 2},
                )
            )
        )
        assert "1 unmapped, 2 drifted" in text

    def test_healthy_binding_renders_no_diagnostic(self):
        """Positive control: the line appears only for an all-fail episode."""
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(_toolgraph_health_lines(self._status(all_bind_failure=None)))
        assert "failed to bind" not in text
        assert "active (graph generation 7" in text

    def test_strict_reload_failure_drops_the_stale_bind_diagnosis(self, tmp_path, caplog):
        """Fail-closed supersedes binding; the old cause must not survive it."""
        manager, bundle_path, tool = _manager(tmp_path)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert manager.get_toolgraph_status()["all_bind_failure"] == "unmapped"

        bundle_path.write_bytes(b"{ corrupt")
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        status = manager.get_toolgraph_status()
        assert status["withholding_all"] == "toolgraph_protocol_error"
        assert status["all_bind_failure"] is None, "a protocol error is not a mapping failure"
        assert status["bind_stats"] == {}

    def test_review_mode_last_known_good_keeps_reporting_its_bind_failure(self, tmp_path, caplog):
        """The LKG snapshot still enforces, so its diagnosis is still live."""
        manager, bundle_path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
        manager._config.toolgraph.server_name_map = {"srv": "wrong-name"}
        _write_bundle(bundle_path, _bundle(tool, profile="review"))
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        bundle_path.write_bytes(b"{ corrupt")
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)

        status = manager.get_toolgraph_status()
        assert status["using_last_known_good"] is True
        assert status["all_bind_failure"] == "unmapped"
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(_toolgraph_health_lines(status))
        assert "DEGRADED" in text
        assert "toolgraph.server_name_map" in text, "the hint must survive degradation"

    def test_fail_closed_hides_the_bind_diagnostic(self):
        """Nothing is withheld for a binding reason when a knob fired closed."""
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(
            _toolgraph_health_lines(
                self._status(withholding_all="toolgraph_protocol_error", degraded=True)
            )
        )
        assert "WITHHOLDING ALL" in text
        assert "failed to bind" not in text

    def test_degraded_last_known_good_still_shows_the_diagnostic(self):
        from memtomem_stm.server import _toolgraph_health_lines

        text = "\n".join(
            _toolgraph_health_lines(
                self._status(
                    degraded=True,
                    degraded_reason="toolgraph_protocol_error",
                    using_last_known_good=True,
                )
            )
        )
        assert "DEGRADED" in text
        assert "toolgraph.server_name_map" in text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission semantics")
class TestBundleProvenanceAdvisory:
    """The bundle is unsigned enforcement authority: who can replace it matters.

    Every case here is about *write* access, never read access -- a 0644 bundle
    holds no secrets and must stay silent.
    """

    def test_a_normal_private_bundle_is_silent(self, tmp_path):
        """Positive control: the default install must not cry wolf."""
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        tmp_path.chmod(0o755)
        assert bundle_provenance_warnings(bundle) == []

    def test_world_readable_is_not_a_finding(self, tmp_path):
        """0644 is fine -- this check is about substitution, not secrecy."""
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        assert bundle_provenance_warnings(bundle) == []

    @pytest.mark.parametrize("mode", [0o666, 0o622, 0o646])
    def test_group_or_world_writable_file_is_a_finding(self, tmp_path, mode):
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(mode)
        findings = bundle_provenance_warnings(bundle)
        assert any("rename its entries" in f or "writable by group/other" in f for f in findings)

    def test_a_symlink_we_alone_can_replace_is_silent(self, tmp_path):
        """Positive control: a link is only a vector if someone can re-point it.

        POSIX has no way to edit a link's target in place -- replacing it needs
        write and search on the directory holding it. A link in a directory only
        we can write redirects nothing.
        """
        real = tmp_path / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        link = tmp_path / "policy-bundle.json"
        link.symlink_to(real)
        tmp_path.chmod(0o755)
        assert bundle_provenance_warnings(link) == []

    def test_a_foreign_symlink_in_a_sticky_dir_is_a_finding(self, tmp_path, monkeypatch):
        """Sticky stops others touching OUR entries -- not an owner touching theirs.

        `/tmp` at 01777 is the case: a link we do not own is its owner's to
        unlink and recreate at will, while the chain it resolves into stays
        perfectly secure. Only the link's st_uid is faked -- patching geteuid
        would make the parent foreign too and fire the check for another reason.
        """
        home = tmp_path / "sticky"
        home.mkdir()
        real = tmp_path / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        link = home / "policy-bundle.json"
        link.symlink_to(real)
        home.chmod(0o1777)
        real_lstat = os.lstat

        def fake_lstat(p, *a, **kw):
            info = real_lstat(p, *a, **kw)
            if str(p) != str(link):
                return info
            fields = list(info)
            fields[4] = 999999  # st_uid
            return os.stat_result(fields)

        monkeypatch.setattr(toolgraph_bundle_mod.os, "lstat", fake_lstat)
        try:
            findings = bundle_provenance_warnings(link)
            assert any(str(link) in f and "uid 999999" in f for f in findings)
        finally:
            home.chmod(0o755)

    def test_a_foreign_symlink_in_a_group_only_sticky_dir_warns_conservatively(
        self, tmp_path, monkeypatch
    ):
        """A 01770 dir warns even though we cannot prove the owner is in its group.

        A deliberate false positive: resolving a foreign uid's groups means
        pwd/grp lookups that fail or stall exactly where it matters (LDAP,
        containers, no local passwd entry). When membership cannot be
        established, warn and let a human judge.
        """
        home = tmp_path / "groupsticky"
        home.mkdir()
        real = tmp_path / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        link = home / "policy-bundle.json"
        link.symlink_to(real)
        home.chmod(0o1770)
        real_lstat = os.lstat

        def fake_lstat(p, *a, **kw):
            info = real_lstat(p, *a, **kw)
            if str(p) != str(link):
                return info
            fields = list(info)
            fields[4] = 999999  # st_uid
            return os.stat_result(fields)

        monkeypatch.setattr(toolgraph_bundle_mod.os, "lstat", fake_lstat)
        try:
            findings = bundle_provenance_warnings(link)
            assert any(str(link) in f and "uid 999999" in f for f in findings)
        finally:
            home.chmod(0o755)

    def test_our_own_symlink_in_a_sticky_dir_is_silent(self, tmp_path):
        """Positive control: sticky genuinely protects the entries we own."""
        home = tmp_path / "sticky"
        home.mkdir()
        real = tmp_path / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        link = home / "policy-bundle.json"
        link.symlink_to(real)
        home.chmod(0o1777)
        try:
            assert bundle_provenance_warnings(link) == []
        finally:
            home.chmod(0o755)

    def test_a_symlink_others_can_replace_is_a_finding(self, tmp_path):
        home = tmp_path / "toolgraph"
        home.mkdir()
        real = tmp_path / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        link = home / "policy-bundle.json"
        link.symlink_to(real)
        home.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(link)
            assert any(str(link) in f and "re-pointed" in f for f in findings)
        finally:
            home.chmod(0o755)

    def test_world_writable_parent_lets_the_bundle_be_replaced(self, tmp_path):
        home = tmp_path / "toolgraph"
        home.mkdir()
        bundle = home / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        home.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(bundle)
            assert any("can be replaced" in f and str(home) in f for f in findings)
        finally:
            home.chmod(0o755)

    def test_sticky_world_writable_parent_is_not_a_finding(self, tmp_path):
        """Positive control: /tmp-style dirs already stop non-owners renaming."""
        home = tmp_path / "sticky"
        home.mkdir()
        bundle = home / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        home.chmod(0o1777)
        try:
            assert bundle_provenance_warnings(bundle) == []
        finally:
            home.chmod(0o755)

    def test_a_grandparent_is_walked_too(self, tmp_path):
        outer = tmp_path / "outer"
        inner = outer / "inner"
        inner.mkdir(parents=True)
        bundle = inner / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        outer.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(bundle)
            assert any(str(outer) in f and "can be replaced" in f for f in findings)
        finally:
            outer.chmod(0o755)

    def test_foreign_owner_is_reported_for_the_file_and_for_ancestors(self, tmp_path, monkeypatch):
        """Another user owning either can chmod and rewrite the policy at will.

        Both halves are asserted by NAME: pretending to be a foreign euid makes
        the whole tree foreign, so a generic "some finding says foreign" check
        would still pass with the file-owner branch deleted.
        """
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        monkeypatch.setattr(toolgraph_bundle_mod.os, "geteuid", lambda: 999999)
        findings = bundle_provenance_warnings(bundle)
        # Exact prefixes: `str(tmp_path)` is a substring of `str(bundle)`, so a
        # loose `in` check would let the file's finding satisfy both assertions.
        assert any(f.startswith(f"{bundle} is owned by uid ") for f in findings)
        assert any(f.startswith(f"{tmp_path} is owned by uid ") for f in findings)

    @pytest.mark.parametrize("mode", [0o722, 0o702])
    def test_a_write_bit_without_search_cannot_rename_and_is_silent(self, tmp_path, mode):
        """Positive control: renaming needs write AND execute on the directory."""
        home = tmp_path / "toolgraph"
        home.mkdir()
        bundle = home / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        home.chmod(mode)
        try:
            assert bundle_provenance_warnings(bundle) == []
        finally:
            home.chmod(0o755)

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            (0o755, ""),  # the normal case
            (0o777, "group/other"),
            (0o775, "group"),
            (0o757, "other"),
            (0o722, ""),  # write, no search: names inside cannot be resolved
            (0o702, ""),
            (0o622, ""),  # not reachable via lstat either, but pin the rule
            (0o1777, ""),  # sticky: only an entry's owner may rename it
        ],
    )
    def test_entry_renamers_needs_write_and_search_in_the_same_class(self, mode, expected):
        """The permission rule itself, independent of any reachable fixture."""
        assert toolgraph_bundle_mod._entry_renamers(mode) == expected

    def test_a_symlinked_component_followed_by_dotdot_inspects_what_loads(
        self, tmp_path, monkeypatch
    ):
        """`link/..` resolves against the link's TARGET, not the text before it.

        A lexical abspath would inspect `<cwd>/bundle` while the loader opens
        `<target parent>/bundle` -- reporting all-clear about a file nothing
        enforces.
        """
        exposed = tmp_path / "exposed"
        real = exposed / "real"
        work = tmp_path / "work"
        real.mkdir(parents=True)
        work.mkdir()
        bundle = exposed / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        (work / "link").symlink_to(real)
        # A decoy at the path a lexical `..` collapse would land on.
        decoy = work / "policy-bundle.json"
        decoy.write_bytes(b"{}")
        decoy.chmod(0o644)
        work.chmod(0o755)
        exposed.chmod(0o777)
        monkeypatch.chdir(work)
        try:
            configured = Path("link/../policy-bundle.json")
            assert os.path.realpath(configured) == str(bundle), "fixture: the loader opens `bundle`"
            findings = bundle_provenance_warnings(configured)
            # The exposed directory is on the RESOLVED chain; a lexical `..`
            # collapse would have landed on `work` and reported all-clear.
            assert any(str(exposed) in f and "can be replaced" in f for f in findings)
            assert not any(str(decoy) in f for f in findings), "the decoy is not what loads"
            # `work` holds the link but only we can write it, so the link itself
            # redirects nothing -- both rules compose.
            assert not any("re-pointed" in f for f in findings)
        finally:
            exposed.chmod(0o755)

    def test_a_relative_path_still_walks_above_the_working_directory(self, tmp_path, monkeypatch):
        """`bundle_path` may be relative; `Path.parents` would stop at `.`."""
        outer = tmp_path / "outer"
        inner = outer / "inner"
        inner.mkdir(parents=True)
        bundle = inner / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        inner.chmod(0o755)
        outer.chmod(0o777)
        monkeypatch.chdir(inner)
        try:
            findings = bundle_provenance_warnings(Path("policy-bundle.json"))
            assert any(str(outer) in f and "can be replaced" in f for f in findings)
        finally:
            outer.chmod(0o755)

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS chmod +a ACL syntax")
    def test_an_acl_granting_write_is_a_documented_blind_spot(self, tmp_path):
        """Pins the SCOPE claim: mode/uid only, so an ACL reads as clean.

        Not a wish -- `everyone allow write` on a 0644 file really is invisible
        here. The docstring says so; this makes the limit fail loudly if anyone
        later believes silence is an assurance.
        """
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o644)
        tmp_path.chmod(0o755)
        added = subprocess.run(
            ["chmod", "+a", "everyone allow write,delete", str(bundle)],
            capture_output=True,
        )
        if added.returncode != 0:  # pragma: no cover - filesystem without ACLs
            pytest.skip("filesystem does not support ACLs")
        # Assert the ACL stuck, NOT how it prints: `ls -le` renders the
        # principal as `group:everyone` on some macOS hosts and as its
        # well-known UUID on others, so matching the name passes only where it
        # happens to be spelled that way.
        listing = subprocess.run(["ls", "-le", str(bundle)], capture_output=True, text=True).stdout
        # `allow` AND `write` on the same ACE: an unrelated `allow read` would
        # make this pass while proving nothing about the blind spot.
        assert re.search(r"^\s*\d+:.*\ballow\b[^\n]*\bwrite\b", listing, re.MULTILINE), (
            f"fixture: a write-granting ACL is really there -- got {listing!r}"
        )
        assert stat.S_IMODE(bundle.stat().st_mode) == 0o644, "fixture: mode still looks private"
        assert bundle_provenance_warnings(bundle) == [], (
            "mode/uid analysis cannot see ACLs -- if this ever starts failing, the "
            "scope note in bundle_provenance_warnings' docstring is now wrong"
        )

    def test_a_chained_symlink_hop_in_an_exposed_dir_is_a_finding(self, tmp_path):
        """`a/bundle -> b/link2 -> c/real`: the middle hop is on neither walk.

        The ancestor analysis follows the resolved chain (`c`), and stopping at
        the configured path's first link never reaches `b`. Anyone with
        write+search on `b` re-points what the loader opens.
        """
        a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
        for d in (a, b, c):
            d.mkdir()
        real = c / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        (b / "link2").symlink_to(real)
        bundle = a / "policy-bundle.json"
        bundle.symlink_to(b / "link2")
        a.chmod(0o755)
        c.chmod(0o755)
        b.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(bundle)
            assert any(str(b / "link2") in f and "re-pointed" in f for f in findings)
        finally:
            b.chmod(0o755)

    def test_a_chained_symlink_through_secure_dirs_is_silent(self, tmp_path):
        """Positive control: chasing hops must not invent findings."""
        a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"
        for d in (a, b, c):
            d.mkdir()
            d.chmod(0o755)
        real = c / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        (b / "link2").symlink_to(real)
        bundle = a / "policy-bundle.json"
        bundle.symlink_to(b / "link2")
        assert bundle_provenance_warnings(bundle) == []

    def test_one_link_reached_by_two_spellings_reports_once(self, tmp_path):
        """`link/../link/x` traverses the same entry twice; it is one fact."""
        sub = tmp_path / "sub"
        sub.mkdir()
        real = sub / "policy-bundle.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        (tmp_path / "link").symlink_to(sub)
        tmp_path.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(
                tmp_path / "link" / ".." / "link" / "policy-bundle.json"
            )
            assert len([f for f in findings if "re-pointed" in f]) == 1
        finally:
            tmp_path.chmod(0o755)

    def test_a_hard_linked_twin_is_judged_on_its_own_parent(self, tmp_path):
        """Identity is the directory ENTRY, not the inode.

        Symlinks can be hard-linked, so two entries under parents with
        different permissions share one inode. Keying dedup on the inode let a
        secure sighting suppress the exposed twin traversed right after it.
        """
        secure, exposed = tmp_path / "secure", tmp_path / "exposed"
        secure.mkdir()
        exposed.mkdir()
        # One inode, two entries; the content routes through the other parent,
        # so a single scan meets the secure entry first and the exposed second.
        (secure / "link").symlink_to("../exposed/link")
        os.link(secure / "link", exposed / "link", follow_symlinks=False)
        assert os.lstat(secure / "link").st_ino == os.lstat(exposed / "link").st_ino
        tmp_path.chmod(0o755)
        secure.chmod(0o755)
        exposed.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(secure / "link")
            assert any("exposed" in f and "re-pointed" in f for f in findings)
        finally:
            exposed.chmod(0o755)

    def test_an_unstattable_parent_skips_the_report_not_the_rest_of_the_scan(
        self, tmp_path, monkeypatch
    ):
        """Judging one entry needs its parent; the hops beyond it do not."""
        first, exposed = tmp_path / "first", tmp_path / "exposed"
        first.mkdir()
        exposed.mkdir()
        real = exposed / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        (exposed / "hop2").symlink_to(real)
        bundle = first / "policy-bundle.json"
        bundle.symlink_to(exposed / "hop2")
        tmp_path.chmod(0o755)
        first.chmod(0o755)
        exposed.chmod(0o777)
        real_stat = os.stat

        def fake_stat(p, *a, **kw):
            # Only the FIRST link's parent is unstattable (a race, in practice).
            if str(p) == str(first):
                raise PermissionError("simulated race")
            return real_stat(p, *a, **kw)

        monkeypatch.setattr(toolgraph_bundle_mod.os, "stat", fake_stat)
        try:
            findings = bundle_provenance_warnings(bundle)
            assert any(str(exposed / "hop2") in f and "re-pointed" in f for f in findings), (
                "the downstream hop must still be reported"
            )
        finally:
            exposed.chmod(0o755)

    def test_a_symlink_cycle_terminates(self, tmp_path):
        """A loop must exhaust the hop budget, not the stack."""
        first = tmp_path / "first"
        second = tmp_path / "second"
        first.symlink_to(second)
        second.symlink_to(first)
        assert bundle_provenance_warnings(first) == []

    def test_a_relative_link_target_resolves_against_the_links_own_dir(self, tmp_path):
        exposed = tmp_path / "exposed"
        exposed.mkdir()
        real = exposed / "real.json"
        real.write_bytes(b"{}")
        real.chmod(0o644)
        (exposed / "link2").symlink_to("real.json")  # relative target
        bundle = tmp_path / "policy-bundle.json"
        bundle.symlink_to(exposed / "link2")
        tmp_path.chmod(0o755)
        exposed.chmod(0o777)
        try:
            findings = bundle_provenance_warnings(bundle)
            assert any(str(exposed / "link2") in f and "re-pointed" in f for f in findings)
        finally:
            exposed.chmod(0o755)

    def test_an_unresolvable_home_is_not_this_diagnostic_s_problem(self):
        """`expanduser` raises RuntimeError, not OSError, for `~nosuchuser`."""
        assert bundle_provenance_warnings(Path("~nosuchuser/policy-bundle.json")) == []

    def test_a_missing_bundle_is_not_this_diagnostic_s_problem(self, tmp_path):
        assert bundle_provenance_warnings(tmp_path / "absent.json") == []

    def test_windows_is_a_noop(self, tmp_path, monkeypatch):
        bundle = tmp_path / "policy-bundle.json"
        bundle.write_bytes(b"{}")
        bundle.chmod(0o666)
        assert bundle_provenance_warnings(bundle), "sanity: POSIX would flag this"
        monkeypatch.setattr(toolgraph_bundle_mod.sys, "platform", "win32")
        assert bundle_provenance_warnings(bundle) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission semantics")
class TestBundleProvenanceWiring:
    def test_adopting_an_exposed_bundle_warns_once_per_finding_set(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        _write_bundle(bundle_path, _bundle(tool))
        tmp_path.chmod(0o777)
        try:
            with caplog.at_level("WARNING"):
                manager._refresh_toolgraph_bundle(force=True)
                manager._refresh_toolgraph_bundle(force=True)
            assert caplog.text.count("not protected from substitution") == 1
            # Advisory: the bundle is adopted regardless.
            assert manager._toolgraph_policy_snapshot is not None
            assert manager._toolgraph_withhold_all is None
        finally:
            tmp_path.chmod(0o755)

    def test_a_safe_bundle_stays_silent(self, tmp_path, caplog):
        manager, bundle_path, tool = _manager(tmp_path)
        _write_bundle(bundle_path, _bundle(tool))
        tmp_path.chmod(0o755)
        with caplog.at_level("WARNING"):
            manager._refresh_toolgraph_bundle(force=True)
        assert "not protected from substitution" not in caplog.text


def test_contract_digest_survives_a_surrogate_in_upstream_metadata():
    """``name``/``description``/``input_schema`` come from live ``tools/list``
    metadata, which nothing gates — the entry-field check #758 added covers what
    *this machine's* config can carry, not what an upstream sends back. The
    digest encodes its canonical bytes, so such metadata raised (#761).
    """
    digest = tool_contract_digest(
        server="graph-srv",
        name="read",
        description="hostile\ud800",
        input_schema={"type": "object", "title": "t\udfffx"},
        annotations=None,
    )
    assert len(digest) == 64

    # Still a fingerprint: the escape happens before the hash, so distinct
    # metadata keeps producing distinct digests rather than collapsing.
    other = tool_contract_digest(
        server="graph-srv",
        name="read",
        description="hostile\udfff",
        input_schema={"type": "object", "title": "t\udfffx"},
        annotations=None,
    )
    assert other != digest


def test_contract_digest_is_byte_identical_for_clean_metadata():
    """The producer (``toolgraph.artifacts.canonical_json_bytes``) uses exactly
    these arguments and raises on a surrogate itself, so no published bundle can
    hold a digest for surrogate-bearing metadata. Escaping only has to leave
    clean metadata alone — which is what keeps every existing bundle binding.
    """
    contract = {
        "server": "graph-srv",
        "name": "read",
        "description": "Read data 서버 🚀",
        "input_schema": {"type": "object"},
        "read_only_hint": True,
        "destructive_hint": None,
        "idempotent_hint": None,
        "open_world_hint": None,
    }
    expected = (
        json.dumps(contract, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode("utf-8")
    assert canonical_json_bytes(contract) == expected


def test_metadata_drifting_to_a_surrogate_drifts_one_tool_not_the_catalog(tmp_path):
    """The reachable shape is metadata *drift*, which is what the digest exists
    to detect. A bundle can only ever be published for clean metadata — the
    producer's own ``canonical_json_bytes`` raises otherwise — but it keys on the
    tool *name*, so a tool crawled clean and later serving a surrogate in its
    description binds by name, reaches the digest, and raised.

    The digest runs inside the bind loop over every tool of every connection,
    and neither call site guards ``UnicodeEncodeError``: the reload site's
    ``except`` catches only ``(OSError, PolicyBundleError)`` and the startup
    apply sits outside the ``try`` entirely. So one drifted tool took down every
    ``tools/list`` and ``tools/call`` in bundle mode, not just its own (#761).
    """
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    # Bundle published while BOTH tools were clean.
    clean_publish = _tool(name="publish", description="Publish a draft")
    doc = _bundle(tool, profile="review")
    doc["tools"].append(
        {
            "tool_key": "graph-srv::publish",
            "tool_contract_digest": tool_contract_digest(
                server="graph-srv",
                name=clean_publish.name,
                description=clean_publish.description,
                input_schema=clean_publish.input_schema,
                annotations=clean_publish.annotations,
            ),
            "decision": "eligible",
            "risk_score": 0.1,
        }
    )
    _write_bundle(path, doc)

    # Upstream now serves a surrogate in that tool's description.
    connection = manager._connections["srv"]
    manager._connections["srv"] = UpstreamConnection(
        name=connection.name,
        config=connection.config,
        session=connection.session,
        tools=[tool, _tool(name="publish", description="Publish a draft\ud800")],
    )

    manager._refresh_toolgraph_bundle(force=True, startup=True)

    # Fail-closed on the drifted tool, which is the correct outcome: the escaped
    # digest cannot match a digest no producer could have published.
    assert manager._toolgraph_external_rejects[("srv", "publish")] == REASON_TOOLGRAPH_DRIFTED
    # The point of the test: its clean sibling still bound normally.
    assert ("srv", "read") not in manager._toolgraph_external_rejects
    assert manager._toolgraph_bind_stats["catalog_total"] == 2
    assert manager._toolgraph_bind_stats["stm_drifted"] == 1


@pytest.mark.parametrize("decision", [[], {}, None, True, 1], ids=type)
def test_parser_rejects_a_non_string_decision_as_a_bundle_error(decision):
    """An unhashable ``decision`` used to escape the set-membership check as
    a ``TypeError`` (#1176); every non-string shape is a bundle error."""
    doc = _bundle(_tool())
    doc["tools"][0]["decision"] = decision
    with pytest.raises(PolicyBundleError, match=r"tools\[0\]\.decision is invalid"):
        _parse(doc)


def test_parser_rejects_an_integer_literal_past_the_digit_limit():
    """``json.loads`` raises a plain ``ValueError`` (not ``JSONDecodeError``)
    for an integer literal longer than ``sys.get_int_max_str_digits()``."""
    payload = canonical_json_bytes(_bundle(_tool())).replace(
        b'"generation":7', b'"generation":' + b"1" * 5000
    )
    assert b"1" * 5000 in payload  # the replacement found the canonical spelling
    with pytest.raises(PolicyBundleError, match="not valid UTF-8 JSON") as info:
        parse_policy_bundle(payload, expected_agent="stm-proxy", expected_profile="strict")
    assert isinstance(info.value.__cause__, ValueError)
    assert not isinstance(info.value.__cause__, json.JSONDecodeError)


def test_parser_wraps_decoder_recursion_error(monkeypatch):
    def too_deep(*args, **kwargs):
        raise RecursionError("injected decoder recursion limit")

    monkeypatch.setattr(json, "loads", too_deep)
    with pytest.raises(PolicyBundleError, match="nested too deeply") as info:
        parse_policy_bundle(b"[]", expected_agent="stm-proxy", expected_profile="strict")
    assert isinstance(info.value.__cause__, RecursionError)


def test_parser_rejects_deep_malformed_json():
    with pytest.raises(PolicyBundleError):
        parse_policy_bundle(b"[" * 100_000, expected_agent="stm-proxy", expected_profile="strict")


# --- Live config edits against an unchanged bundle (#1586) -----------------
#
# The refresh's fast path compared only the bundle file's stamp, so a live edit
# of an input the validation or the bind reads — the agent, either profile, the
# bundle path, the server-name map, the penalty scale — never reached them while
# the file stayed the same. Each edit below goes through the real config loader
# (file + mtime), as an operator's edit would.


def _edit_config(
    manager,
    tmp_path: Path,
    path: Path,
    *,
    profile: str = "strict",
    query_profile: str | None = None,
    **toolgraph: object,
) -> None:
    payload = _bundle_config(path, profile=profile)
    if query_profile is not None:
        payload["toolgraph"]["query_profile"] = query_profile
    payload["toolgraph"].update(toolgraph)
    _reload_config(manager, tmp_path, payload)


def _spy_bundle_loads(monkeypatch) -> Mock:
    spy = Mock(wraps=manager_mod.load_policy_bundle)
    monkeypatch.setattr(manager_mod, "load_policy_bundle", spy)
    return spy


@pytest.mark.asyncio
async def test_live_agent_change_withholds_an_unchanged_strict_bundle_at_the_next_call(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"

    _edit_config(manager, tmp_path, path, agent_id="other-agent")
    # The call is the first thing to run after the edit, so it is the call
    # path's own refresh that sees the new agent, not an earlier list build.
    with pytest.raises(ToolError, match=REASON_TOOLGRAPH_PROTOCOL_ERROR):
        await manager.call_tool("srv", "read", {})
    manager._call_tool_guarded.assert_awaited_once()
    status = manager.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["withholding_all"] == REASON_TOOLGRAPH_PROTOCOL_ERROR

    _edit_config(manager, tmp_path, path)
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["degraded"] is False


@pytest.mark.asyncio
async def test_live_agent_change_withholds_an_unchanged_strict_bundle_from_the_next_list(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert [item.original_name for item in manager.get_proxy_tools()] == ["read"]

    _edit_config(manager, tmp_path, path, agent_id="other-agent")
    assert manager.get_proxy_tools() == []


@pytest.mark.asyncio
async def test_live_query_profile_change_alone_withholds_under_strict(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"

    _edit_config(manager, tmp_path, path, query_profile="review")
    with pytest.raises(ToolError, match=REASON_TOOLGRAPH_PROTOCOL_ERROR):
        await manager.call_tool("srv", "read", {})
    manager._call_tool_guarded.assert_awaited_once()


@pytest.mark.asyncio
async def test_live_exposure_profile_change_alone_rejects_the_bundle(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["degraded"] is False

    digest = manager.get_toolgraph_status()["bundle_digest"]
    assert digest is not None

    # exposure moves to review; query_profile stays strict, so they disagree.
    _edit_config(manager, tmp_path, path, profile="review", query_profile="strict")
    assert await manager.call_tool("srv", "read", {}) == "ok"
    status = manager.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["withholding_all"] is None
    # What `gateway mode` tells a running server's operator (#1613): the
    # previous bundle snapshot is kept.
    assert status["using_last_known_good"] is True
    assert status["bundle_digest"] == digest


@pytest.mark.parametrize("profile", [ExposureProfile.REVIEW, ExposureProfile.EXPLORE])
def test_a_non_strict_startup_with_mismatched_profiles_runs_without_the_bundle(
    tmp_path, caplog, profile
):
    """`gateway mode`'s non-strict mismatch warning, pinned at the runtime (#1613).

    The bundle on disk is otherwise valid, so the mismatch is what rejects it.
    """
    manager, path, tool = _manager(tmp_path, profile=profile)
    manager._config.toolgraph.query_profile = "strict"
    _write_bundle(path, _bundle(tool, profile=profile.value))

    with caplog.at_level(logging.WARNING, logger=manager_mod.__name__):
        manager._refresh_toolgraph_bundle(force=True, startup=True)

    status = manager.get_toolgraph_status()
    assert manager._toolgraph_policy_snapshot is None
    assert status["degraded"] is True
    assert status["withholding_all"] is None
    assert status["using_last_known_good"] is False
    assert "toolgraph.query_profile must match exposure.profile" in caplog.text
    assert [item.original_name for item in manager.get_proxy_tools()] == ["read"]


@pytest.mark.asyncio
async def test_live_profile_pair_change_rechecks_the_bundles_declared_profile(tmp_path):
    """Both settings move together, so the equality guard passes and only the
    loader's check of the profile the bundle declares can catch the change."""
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"

    _edit_config(manager, tmp_path, path, profile="strict")
    with pytest.raises(ToolError, match=REASON_TOOLGRAPH_PROTOCOL_ERROR):
        await manager.call_tool("srv", "read", {})
    manager._call_tool_guarded.assert_awaited_once()


@pytest.mark.asyncio
async def test_review_keeps_the_last_known_good_bundle_after_a_live_agent_change(tmp_path):
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review", decision="rejected"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["would_block_calls"] == 1

    _edit_config(manager, tmp_path, path, profile="review", agent_id="other-agent")
    # The tool is rejected by the kept snapshot, so a call that still counts
    # as would-block proves the snapshot was kept, not dropped.
    assert await manager.call_tool("srv", "read", {}) == "ok"
    status = manager.get_toolgraph_status()
    assert status["degraded"] is True
    assert status["using_last_known_good"] is True
    assert status["would_block_calls"] == 2


@pytest.mark.asyncio
async def test_review_rebinds_the_kept_bundle_to_a_live_server_name_map(tmp_path):
    manager, path, tool = _manager(tmp_path, profile=ExposureProfile.REVIEW)
    _write_bundle(path, _bundle(tool, profile="review"))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    path.write_text("broken", encoding="utf-8")
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager.get_toolgraph_status()["using_last_known_good"] is True
    assert manager.get_toolgraph_status()["would_block_calls"] == 0

    _edit_config(manager, tmp_path, path, profile="review", server_name_map={"srv": "renamed"})
    assert await manager.call_tool("srv", "read", {}) == "ok"
    assert manager._toolgraph_external_rejects == {("srv", tool.name): REASON_TOOLGRAPH_UNMAPPED}
    assert manager.get_toolgraph_status()["would_block_calls"] == 1


@pytest.mark.asyncio
async def test_strict_rejection_then_review_restores_the_bind_diagnostics(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    bound = manager.get_toolgraph_status()["bind_stats"]
    assert bound["catalog_total"] == 1
    path.write_text("broken", encoding="utf-8")
    manager._refresh_toolgraph_bundle()
    assert manager.get_toolgraph_status()["bind_stats"] == {}

    _edit_config(manager, tmp_path, path, profile="review")
    manager._refresh_toolgraph_bundle()
    status = manager.get_toolgraph_status()
    assert status["using_last_known_good"] is True
    assert status["bind_stats"] == bound


@pytest.mark.asyncio
async def test_live_server_name_map_change_rebinds_an_unchanged_strict_bundle(tmp_path):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    manager._call_tool_guarded = AsyncMock(return_value=("ok", False))
    assert await manager.call_tool("srv", "read", {}) == "ok"

    _edit_config(manager, tmp_path, path, server_name_map={"srv": "renamed"})
    with pytest.raises(ToolError, match=REASON_TOOLGRAPH_UNMAPPED):
        await manager.call_tool("srv", "read", {})
    manager._call_tool_guarded.assert_awaited_once()


def test_live_risk_penalty_scale_change_rebinds_without_rereading(tmp_path, monkeypatch):
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    loads = _spy_bundle_loads(monkeypatch)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert manager._toolgraph_risk_penalties == {("srv", tool.name): 0.8}
    assert loads.call_count == 1

    _edit_config(manager, tmp_path, path, risk_penalty_scale=0.5)
    manager._refresh_toolgraph_bundle()
    assert manager._toolgraph_risk_penalties == {("srv", tool.name): 0.4}
    assert loads.call_count == 1


def test_live_bundle_path_alias_reloads_and_a_failed_bind_retries(tmp_path, monkeypatch):
    """A hardlink has the stamp of the file it aliases, so only the path can
    tell the refresh that the config now names another file."""
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    loads = _spy_bundle_loads(monkeypatch)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert loads.call_count == 1
    alias = tmp_path / "alias-bundle.json"
    os.link(path, alias)
    payload = _bundle_config(alias)
    _reload_config(manager, tmp_path, payload)

    real_apply = manager._apply_toolgraph_policy_snapshot
    manager._apply_toolgraph_policy_snapshot = Mock(side_effect=RuntimeError("bind bug"))
    with pytest.raises(RuntimeError, match="bind bug"):
        manager._refresh_toolgraph_bundle()
    assert loads.call_count == 2

    # The failed bind published nothing, so the next refresh tries again.
    manager._apply_toolgraph_policy_snapshot = real_apply
    manager._refresh_toolgraph_bundle()
    assert loads.call_count == 3
    manager._refresh_toolgraph_bundle()
    assert loads.call_count == 3


def test_an_equal_config_generation_keeps_the_fast_path(tmp_path, monkeypatch):
    """Control: a reload that changes nothing the refresh reads re-reads nothing."""
    manager, path, tool = _manager(tmp_path)
    _write_bundle(path, _bundle(tool))
    loads = _spy_bundle_loads(monkeypatch)
    manager._refresh_toolgraph_bundle(force=True, startup=True)
    assert loads.call_count == 1
    seeded = manager._config_loader.current
    binds = Mock(wraps=manager._apply_toolgraph_policy_snapshot)
    manager._apply_toolgraph_policy_snapshot = binds

    _edit_config(manager, tmp_path, path)
    manager._refresh_toolgraph_bundle()
    manager._refresh_toolgraph_bundle()
    # A new generation was adopted (not the seeded object kept), with equal inputs.
    assert manager._config_loader.current is not seeded
    assert manager._config_loader.current.toolgraph.agent_id == "stm-proxy"
    assert loads.call_count == 1
    binds.assert_not_called()

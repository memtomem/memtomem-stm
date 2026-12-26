"""Compatibility layer for registering proxy tools with the correct schema.

The SDK's ``MCPServer`` (``FastMCP`` before mcp 2.0 — hence this module's
name) infers tool parameter schemas from the handler's function signature.
A proxy handler takes everything the client sent as one dict parameter,
``proxied_arguments``, which produces an incorrect schema (that single
param). This module overrides both the schema AND the validation model so that:
  - Claude sees the upstream tool's actual parameter names
  - SDK validation passes any arguments through to the handler
  - Tool annotations (read_only_hint, destructive_hint) are preserved
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import ConfigDict

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata
from mcp.types import CallToolResult, TextContent

from memtomem_stm.proxy.tool_metadata import (
    PROXIED_PREFIX,
    tag_annotations_title,
    tag_title,
)

logger = logging.getLogger(__name__)


def install_delivery_wire_context(server: MCPServer) -> None:
    """Include negotiated SDK additions/sieving in STM delivery measurements.

    This public middleware context also follows synchronous continuation tools
    into their worker threads. Keep SDK wire-surface knowledge in this adapter.
    """
    from memtomem_stm.proxy.delivery import DeliveryError, wire_projection_scope

    try:
        from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
        from mcp_types import Implementation, SERVER_INFO_META_KEY, methods
        from mcp_types.version import MODERN_PROTOCOL_VERSIONS

        serialize_result = methods.serialize_server_result
    except (ImportError, AttributeError):
        logger.warning(
            "SDK wire projection unavailable; legacy delivery remains available, "
            "structured requests report unsupported_sdk_wire_format"
        )

        def unsupported(data: dict[str, Any]) -> dict[str, Any]:
            raise DeliveryError(
                "This SDK cannot project the negotiated structured wire budget.",
                code="unsupported_sdk_wire_format",
            )

        async def legacy_only(ctx: Any, call_next: Any) -> Any:
            if ctx.method != "tools/call":
                return await call_next(ctx)
            with wire_projection_scope(unsupported):
                return await call_next(ctx)

        server.middleware.append(legacy_only)
        return

    info = Implementation(
        name=server.name,
        version=server.version,
        title=server.title,
        description=server.description,
        website_url=server.website_url,
        icons=server.icons,
    ).model_dump(by_alias=True, mode="json", exclude_none=True)

    async def middleware(ctx: ServerRequestContext[Any], call_next: CallNext) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)
        version = ctx.protocol_version

        def project(data: dict[str, Any]) -> dict[str, Any]:
            value = serialize_result("tools/call", version, data)
            if version in MODERN_PROTOCOL_VERSIONS:
                value.setdefault("resultType", "complete")
                meta = value.get("_meta")
                if meta is None:
                    value["_meta"] = {SERVER_INFO_META_KEY: info}
                elif isinstance(meta, dict) and meta.get(SERVER_INFO_META_KEY) is None:
                    value["_meta"] = {**meta, SERVER_INFO_META_KEY: info}
            return value

        with wire_projection_scope(project):
            return await call_next(ctx)

    server.middleware.append(middleware)


def to_call_tool_result(result: str | list | CallToolResult) -> CallToolResult:
    """Normalize a ``ProxyManager.call_tool`` return into a ``CallToolResult``.

    The proxy handler always returns a full ``CallToolResult`` to the SDK:
    both ``FuncMetadata.convert_result`` and the lowlevel ``call_tool`` handler
    pass a ``CallToolResult`` through verbatim, which is what preserves
    ``structuredContent``/``_meta`` on the wire and the content-block order end
    to end. The ``str``/``list`` shapes wrap into exactly the envelope the
    lowlevel server would synthesize for them (single ``TextContent`` / the
    blocks, no structured content, not an error) — wire-identical to the
    pre-envelope behavior.
    """
    if isinstance(result, CallToolResult):
        return result
    if isinstance(result, str):
        return CallToolResult(content=[TextContent(type="text", text=result)])
    return CallToolResult(content=list(result))


class _ProxyPassthroughArgs(ArgModelBase):
    """Pydantic model that accepts any fields and forwards them as one dict.

    The SDK calls the handler with this dump as keyword arguments. The client's
    fields go one level down, under the handler's one parameter: mcp 2.4 warns
    about a handler that takes ``**kwargs`` and 3.0 is to refuse it (#1832).
    """

    model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

    def model_dump_one_level(self) -> dict[str, Any]:
        result = super().model_dump_one_level()
        if self.__pydantic_extra__:
            result.update(self.__pydantic_extra__)
        return {"proxied_arguments": result}


class _ProxyFuncMetadata(FuncMetadata):
    """FuncMetadata that may CARRY an upstream ``outputSchema`` (the SDK's
    ``Tool.output_schema`` cached_property reads ``fn_metadata.output_schema``,
    which is how the schema reaches tools/list) but never VALIDATES results
    against it: we cannot build a pydantic output model from an arbitrary
    upstream JSON schema, the upstream server already validated its own
    result, and the base ``convert_result`` asserts ``output_model`` is set
    whenever ``output_schema`` is — which would turn every proxied call into
    an AssertionError. The proxy handler always returns a ``CallToolResult``
    (see ``to_call_tool_result``), so the ``super()`` tail is defensive-only.

    ``InputRequiredResult`` (mcp 2.0's multi-round flow) is not special-cased
    here on purpose: it fails the ``CallToolResult`` check and reaches
    ``super()``, which passes it through before touching ``output_model``.
    """

    def convert_result(self, result: Any) -> Any:
        if isinstance(result, CallToolResult):
            return result
        return super().convert_result(result)


_PASSTHROUGH_METADATA = _ProxyFuncMetadata(
    arg_model=_ProxyPassthroughArgs,
    output_schema=None,
    output_model=None,
    wrap_output=False,
)


def _passthrough_metadata(output_schema: dict[str, Any] | None) -> _ProxyFuncMetadata:
    """Passthrough metadata for one proxied tool.

    Returns the shared singleton when the upstream declared no
    ``outputSchema`` (the overwhelmingly common case — keeps object identity
    for existing pins) and a per-tool instance carrying the schema otherwise.
    """
    if output_schema is None:
        return _PASSTHROUGH_METADATA
    return _ProxyFuncMetadata(
        arg_model=_ProxyPassthroughArgs,
        output_schema=output_schema,
        output_model=None,
        wrap_output=False,
    )


def register_proxy_tool(
    server: MCPServer,
    handler: Any,
    info: Any,  # ProxyToolInfo
) -> bool:
    """Register a proxy tool with the upstream's schema, annotations and display metadata.

    *handler* takes one parameter, ``proxied_arguments``: a dict of everything
    the client sent. The name is one an upstream tool is unlikely to use: if an
    SDK refuses the ``fn_metadata`` override below, the signature-derived model
    stays, and a client argument of that name would be taken for the dict.

    Returns whether this call took ownership of the name; the caller removes
    exactly the names that returned True at teardown (#891). False when
    ``add_tool`` fails or the name is already occupied — note that the schema
    overrides further down degrade without giving up ownership, since the tool
    is registered either way. True means the name was free immediately before a
    successful ``add_tool`` — or, when the SDK internals needed to establish
    that are absent, that ``add_tool`` reported success and ownership had to be
    assumed. That fallback is the pre-#891 posture: in an SDK where the name
    cannot be probed, claiming risks removing a tool that was already there,
    while declining would leak every proxied registration in a host that
    outlives the session. Neither is provable, and the leak is the larger of
    the two.
    """
    tagged_annotations = tag_annotations_title(info.annotations, info.server)
    # ``getattr`` + dict narrowing (not attribute access) so a pre-envelope
    # ``ProxyToolInfo`` shape — the degradation tests' SimpleNamespace and
    # MagicMock stand-ins included — still registers rather than aborting
    # before ``add_tool`` or feeding a non-dict into Tool validation.
    raw_output_schema = getattr(info, "output_schema", None)
    raw_meta = getattr(info, "meta", None)
    raw_title = getattr(info, "title", None)
    raw_icons = getattr(info, "icons", None)
    output_schema = raw_output_schema if isinstance(raw_output_schema, dict) else None
    tool_meta = raw_meta if isinstance(raw_meta, dict) else None
    # Tagged here rather than upstream so this call and the credential scan
    # send the client the same string (#895). ``isinstance`` before tagging:
    # the stand-ins above answer every attribute, and an untyped one must not
    # become an ``add_tool`` value the SDK would reject or advertise.
    tool_title = tag_title(raw_title, info.server) if isinstance(raw_title, str) else None
    tool_icons = raw_icons if isinstance(raw_icons, list) and raw_icons else None
    # No ``execution`` kwarg, deliberately: the proxy serves every tool
    # synchronously, so the advertised tool declares no task support (#892).
    # Upstream tools that *require* it are withheld one layer up, in
    # ``tool_eligibility``; the rest advertise as plain sync tools. The pinned
    # SDK offers no seam to forward it through even deliberately — ``add_tool``
    # takes no such kwarg and the server-side ``Tool`` model has no such field
    # — so this comment guards the intent, and
    # ``test_optional_task_upstream_reaches_the_client_without_execution``
    # guards what a client receives if a future SDK grows one.
    add_tool_kwargs: dict[str, Any] = {
        "name": info.prefixed_name,
        # The description arrives already budgeted for this prefix (#893).
        "description": f"{PROXIED_PREFIX}{info.description}",
        "annotations": tagged_annotations,
    }
    if tool_meta is not None:
        # ``meta=`` is public ``add_tool`` API and flows to
        # tools/list as ``_meta``. Passed only when the upstream set it, so
        # meta-less tools produce exactly the pre-envelope call — and an SDK
        # that drops the kwarg fails only meta-bearing tools into the
        # version-drift warning below instead of all of them.
        add_tool_kwargs["meta"] = tool_meta
    if tool_title:
        # Same conditional shape as ``meta``: a tool whose upstream set no
        # title produces exactly the pre-#895 call, and an SDK that drops the
        # kwarg fails only title-bearing tools into the version-drift warning.
        # The tag matches ``annotations.title`` because MCP ranks this field
        # ABOVE it for display — tagging one and not the other would put the
        # unattributed label back in the picker for tools that set both.
        add_tool_kwargs["title"] = tool_title
    if tool_icons is not None:
        # Forwarded verbatim. Icons carry no prose the proxy could budget or
        # rewrite, and their ``src`` is a URL the client resolves itself.
        # Whatever text they do hold has been through the eligibility scan by
        # the time production reaches here — under every profile that runs it,
        # which is every one but ``explore``.
        add_tool_kwargs["icons"] = tool_icons
    # The SDK treats a duplicate ``add_tool`` as a successful no-op: it returns
    # the tool already under that name without inserting the new handler, and
    # ``MCPServer.add_tool`` discards that return value, so a collision is
    # indistinguishable from a fresh registration at the call site. Claiming it
    # would mean overwriting a caller's schema and then deleting their tool at
    # teardown — the embedded/library reuse case #891 is about. Check first and
    # decline the name instead. Guarded like the two version-drift accesses
    # below: an SDK without this internal falls through to ``add_tool``, which
    # is exactly the pre-#891 behavior. When the probe DOES run, reaching it
    # and then a non-raising ``add_tool`` is what makes the ``True`` returned
    # below a fact rather than an assumption — and it stays a fact even if the
    # schema lookup further down fails or comes back empty, because nothing
    # between the two can hand the name to someone else.
    try:
        already_registered = info.prefixed_name in server._tool_manager._tools
    except AttributeError:
        already_registered = False
    if already_registered:
        import logging

        logging.getLogger(__name__).warning(
            "Not registering proxy tool '%s' — a tool is already registered "
            "under that name; leaving the existing one untouched",
            info.prefixed_name,
        )
        return False
    try:
        server.add_tool(handler, **add_tool_kwargs)
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "Failed to register proxy tool '%s' — MCPServer API may have changed",
            info.prefixed_name,
            exc_info=True,
        )
        return False
    try:
        registered = server._tool_manager._tools.get(info.prefixed_name)
    except AttributeError:
        import logging

        logging.getLogger(__name__).warning(
            "Cannot override schema for '%s' — MCPServer internal API changed. "
            "Tool is registered but may show incorrect parameter schema.",
            info.prefixed_name,
        )
        return True
    if registered is not None:
        # Same version-drift posture as the two guards above: a future
        # fastmcp that renames/removes these pydantic fields raises on
        # assignment (pydantic v2 rejects setattr to a non-field), and the
        # caller loops register_proxy_tool with no per-tool guard — one
        # renamed field would otherwise abort registration of every
        # remaining proxied tool and fail server startup.
        #
        # Order matters for a partial failure: fn_metadata (permissive
        # passthrough validation) is written FIRST, so if the parameters
        # write then fails the tool merely advertises a stale default
        # schema while accepting real args. The reverse partial state —
        # advertising the upstream schema while still validating with the
        # original signature-derived model — would reject the very args
        # the advertised schema invites.
        try:
            registered.fn_metadata = _passthrough_metadata(output_schema)
            # ``Tool.output_schema`` is a functools.cached_property over
            # ``fn_metadata.output_schema``; drop any value cached before the
            # overwrite so tools/list reads the upstream schema, not a stale
            # signature-derived one. dict.pop on a pydantic v2 model's
            # ``__dict__`` cannot raise.
            registered.__dict__.pop("output_schema", None)
            if info.input_schema:
                registered.parameters = info.input_schema
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                "Cannot override schema for '%s' — MCPServer internal API changed. "
                "Tool is registered but may show incorrect parameter schema.",
                info.prefixed_name,
                exc_info=True,
            )
    return True

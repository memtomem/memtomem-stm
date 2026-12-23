"""Shared defaults for memtomem CLI commands.

Keep path defaults outside the command modules so help text and runtime
resolution cannot drift when commands live in modules that import each other.
``ProxyConfig.config_path`` keeps an intentionally independent runtime-model
default in ``proxy/config.py`` because the proxy layer must not import CLI code.
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

if TYPE_CHECKING:
    from memtomem_stm.proxy.config import EnvOverlayResult


DEFAULT_PROXY_CONFIG = Path("~/.memtomem/stm_proxy.json")

_CONFIG_PATH_ENV = "MEMTOMEM_STM_PROXY__CONFIG_PATH"

# What ``mms try`` asks of the bundled issue thread, and the per-tool settings it
# reads that thread under; ``mms init --demo`` saves the same settings. A
# per-tool ``max_result_chars`` with no per-tool token budget beside it is
# absolute (``effective_max_result_chars``), so these settings hold whatever
# budget the server entry around them states.
DEMO_QUESTION = "What was the final decision?"
DEMO_TOOL_OVERRIDES: dict[str, dict[str, Any]] = {
    "demo_issue_thread": {"compression": "selective", "max_result_chars": 2000},
}
# The same question as a request to a client set up by ``mms init --demo``,
# whose demo entry has the prefix ``demo``.
DEMO_CLIENT_PROMPT = (
    f"Use the demo__demo_issue_thread tool: {DEMO_QUESTION[0].lower()}{DEMO_QUESTION[1:]}"
)


class ResolvedConfigPath(NamedTuple):
    """A CLI command's proxy-config path plus the source that named it."""

    path: str
    source: Literal["flag", "env", "default"]


def resolve_cli_config_path(
    config_path: str | None, *, overlay: "EnvOverlayResult | None" = None
) -> ResolvedConfigPath:
    """Resolve a command's ``--config`` value: explicit flag > env > default.

    ``None`` means the operator did not type the flag (every ``--config``
    option declares ``default=None``), so the environment governs — resolved
    through ``collect_proxy_env_overrides``, i.e. pydantic-settings' own
    resolution (case folding, the bare ``MEMTOMEM_STM_PROXY`` JSON payload,
    ``__`` explosion), so every spelling that steers the server's
    ``ProxyConfig.config_path`` steers the CLI the same way (#837's lesson:
    never reimplement the settings resolution). Only then the shared default.
    Without this, a no-flag run split across two files: the command's file
    loads used the Click default while its ``STMConfig``-backed checks
    honored the env var (#848).

    The returned path is the raw string: every use site already expands with
    ``Path(...).expanduser().resolve()``, matching how the env value arrives
    (see ``stm_config_for_cli``). A present-but-EMPTY env value falls back to
    the default, as if it were unset. Settings reads it the same way
    (``drop_empty_env_config_path``, #1624), so the server loads the same file;
    the overlay this reads has already dropped it. A non-string value (a JSON
    payload's number, say) also falls through: the server rejects that
    environment at startup, and the CLI keeps its pre-#848 target rather than
    inventing one.

    *overlay* is a ``collect_proxy_env_overrides()`` result the caller also
    reads, so the environment is resolved, and a rejected payload warned
    about, once per command.
    """
    if config_path is not None:
        return ResolvedConfigPath(config_path, "flag")
    if overlay is None:
        from memtomem_stm.proxy.config import collect_proxy_env_overrides

        overlay = collect_proxy_env_overrides()
    fragment = overlay.fragment
    env_value = fragment.get("config_path")
    if isinstance(env_value, str) and env_value:
        return ResolvedConfigPath(env_value, "env")
    return ResolvedConfigPath(str(DEFAULT_PROXY_CONFIG), "default")

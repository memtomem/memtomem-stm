"""Proxy gateway configuration."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import sys
import types
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlparse
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal, Self, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from pydantic.fields import FieldInfo

from memtomem_stm.proxy.token_estimate import MAX_CHAR_BUDGET, tokens_to_chars
from pydantic_core import ErrorDetails
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsError,
)

from memtomem_stm.proxy import prefixes
from memtomem_stm.utils.display import _disp
from memtomem_stm.utils.fileio import read_regular_file, read_regular_file_with_stat
from memtomem_stm.utils.redact import exception_summary

logger = logging.getLogger(__name__)


_PROXY_ENV_PREFIX = "MEMTOMEM_STM_PROXY__"
_PROXY_ENV_BARE = _PROXY_ENV_PREFIX[:-2]  # the block's own name, one JSON payload


_MISSING = object()


#: Floor for ``max_description_chars`` at both the global and the per-server
#: level. ``max_description_chars`` caps the client-visible description, out of
#: which the ``[proxied] `` prefix (10) and a truncation ellipsis (3) are fixed
#: costs; the floor leaves ~19 characters for upstream text (#893).
#:
#: 32 is a usability choice, not the arithmetic minimum. That minimum is 10:
#: registration prepends the prefix unconditionally, so a cap below its length
#: cannot be met at all, while every cap of 10 or more is met exactly. The
#: floor is set where a surviving description can still say something. An
#: upstream that supplies no description contributes no text at any cap, and
#: what is advertised then is the prefixed tool name, budgeted like any other
#: source text (#922) — where once it was the bare prefix (#896). Not imported
#: from ``tool_metadata``, which imports this module.
MIN_DESCRIPTION_CHARS = 32

#: Default for ``max_description_chars`` at both levels.
#:
#: A sanity bound against a pathological upstream, not a token budget: a policy
#: choice with headroom over the tool descriptions sampled in #1015, which is
#: where the measurements and the argument for it live. Set a real budget
#: explicitly when the client pays for every advertised character on every
#: request.
#:
#: One thing to know before lowering it: the convention suffix rides at the END
#: of the advertisement, so both a cap too small to fit it (dropped whole, see
#: ``manager.get_proxy_tools``) and a cap so large the client truncates first
#: can leave the client naming no follow-up tool.
DEFAULT_DESCRIPTION_CHARS = 4000


@dataclass(frozen=True)
class EnvOverlayResult:
    """The resolved proxy env overlay plus the raw variables that produced it.

    ``fragment`` is exactly what settings resolved (plain dicts, no marks) and
    is the only part most callers consume. The raw sides exist for
    ``_env_override_hint``, which attributes validation errors to variables by
    *re-measuring* the environment (leave-one-out trials, see the hint), not
    by inferring which variable supplied which subtree — the reconstruction
    #843 removed after four review rounds each found a fresh counterexample
    in it.

    ``names`` maps each lowered name to the ORIGINAL spelling that supplied
    the surviving value (last case-equivalent spelling wins, matching the
    value collapse in ``_MappingEnvSource._load_env_vars``), so warnings
    render a variable the operator can actually find on a case-sensitive
    system. ``malformed`` records the names settings refuses to decode — a
    per-variable fact, computed once so per-trial rebuilds need not re-probe.

    ``rejected`` records the variables whose payload the overlay dropped
    ENTIRELY rather than carrying into the fragment: a bare
    ``MEMTOMEM_STM_PROXY`` that is not valid JSON, or that decodes to
    something other than an object. Those resolve to an empty fragment, so
    without this field they are indistinguishable from "the operator set
    nothing" — while the server refuses to start on exactly that environment.
    A caller that must not act on a config the operator did not choose reads
    this; ``__bool__`` deliberately stays fragment-only, since the fragment is
    still what merges.
    """

    fragment: dict[str, Any]
    scoped: dict[str, str]
    names: dict[str, str]
    malformed: frozenset[str]
    rejected: frozenset[str] = frozenset()
    # The lowered names in ``malformed`` whose JSON is nested too deeply
    # (``guard_env_decode_depth``, #1590), so a message can say so instead of
    # "not valid JSON".
    too_deep: frozenset[str] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.fragment)


class EnvValueTooDeepError(ValueError):
    """A ``MEMTOMEM_STM_*`` JSON value nested too deeply to accept (#1590).

    Deeper than ``MAX_ENV_JSON_DEPTH``, or too deep for the decoder itself.

    A ``ValueError``, so pydantic-settings raises its usual ``SettingsError``
    for it, with this as the cause. The message is fixed: the value it is about
    is the kind of place a credential gets pasted.
    """

    def __init__(self) -> None:
        super().__init__("nested too deeply to parse")


class _DecodeTooDeep(Exception):
    """A value too deep to accept, on its way out of a settings source.

    Raised for a decoder ``RecursionError`` and for a value that decodes to
    more than ``MAX_ENV_JSON_DEPTH`` levels.

    Not a ``ValueError`` on purpose: pydantic-settings catches ``ValueError``
    from the decoder where a value may stay a raw string (an upstream server
    entry, a dict value), and the depth error would be swallowed there.
    """


# Deepest JSON nesting a ``MEMTOMEM_STM_*`` value may decode to. Where the
# decoder runs out of stack moves with the Python version and the stack size:
# on 3.14 the limit is the C stack, so a value one platform refuses decodes on
# another, and then fails later in validation or ``repr`` (#1590). The cap is
# checked on the decoded tree, so every value that decodes is held to the same
# fixed depth, well below every such limit. A text the decoder itself runs out
# of stack on is refused too; that text can still differ by platform when a
# duplicate key drops the deep member. No setting nests more than a few levels.
MAX_ENV_JSON_DEPTH = 100


def _nested_deeper_than(value: Any, limit: int) -> bool:
    """Whether decoded *value* nests containers more than *limit* deep.

    Iterative, so a tree that only just decoded cannot exhaust the stack here.
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict):
            children: Any = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth >= limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def guard_env_decode_depth(source: EnvSettingsSource) -> None:
    """Make *source* raise ``SettingsError`` for a value too deep to decode.

    A value is too deep when the decoder raises ``RecursionError`` or when it
    decodes to more than ``MAX_ENV_JSON_DEPTH`` levels of containers. Only the
    JSON decoder is guarded: ``RecursionError`` from merging two values that
    each decoded is not this, and still propagates as it is. The two methods
    are replaced on the instance, so the source keeps the settings it was
    built with and any change already made to its ``env_vars``.
    """
    decode = source.decode_complex_value
    prepare = source.prepare_field_value

    def decode_complex_value(field_name: str, field: FieldInfo, value: Any) -> Any:
        try:
            decoded = decode(field_name, field, value)
        except RecursionError:
            raise _DecodeTooDeep from None
        if _nested_deeper_than(decoded, MAX_ENV_JSON_DEPTH):
            raise _DecodeTooDeep
        return decoded

    def prepare_field_value(
        field_name: str, field: FieldInfo, value: Any, value_is_complex: bool
    ) -> Any:
        try:
            return prepare(field_name, field, value, value_is_complex)
        except _DecodeTooDeep:
            raise EnvValueTooDeepError from None

    setattr(source, "decode_complex_value", decode_complex_value)
    setattr(source, "prepare_field_value", prepare_field_value)


def env_error_is_too_deep(exc: BaseException) -> bool:
    """Whether a settings error was caused by a value too deep to decode.

    Only explicit ``__cause__`` links are followed: pydantic-settings and the
    guard both chain with ``from``. ``__context__`` would also reach whatever
    was being handled when the error was raised, so an ordinary malformed value
    probed inside a handler for a depth error would read as one (#1590).
    """
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, (EnvValueTooDeepError, _DecodeTooDeep)):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def drop_empty_env_config_path(proxy_fragment: dict[str, Any]) -> dict[str, Any]:
    """*proxy_fragment* without ``config_path`` when the environment gave it as ``""``.

    An empty value in the environment means the variable is unset (#1624). The
    CLI resolver already read it that way (``resolve_cli_config_path``), while
    settings coerced it to ``Path(".")``, so the server loaded the working
    directory — never a readable config — instead of the file the CLI edits.
    Both readers of the resolved process environment pass its ``proxy``
    fragment through here: the settings build (``STMConfig``'s environment
    source) and the overlay merged over a loaded file. A dotenv file read by
    ``STMConfig(_env_file=...)`` is not one of them; no shipped entry point
    builds that way.

    It applies to the value that won the environment's own resolution, so an
    empty flat ``…__CONFIG_PATH`` that outranks a bare ``MEMTOMEM_STM_PROXY``
    payload naming a file still reads as unset, as it does in the CLI. Only
    the exact empty ``str`` is dropped. Every other value, ``" "`` included,
    passes through unchanged, and validation judges it. A value given as an
    init kwarg or stored in a config file is not an environment value and
    never passes through here.
    """
    # Exact type, then str's own comparison: a hand-built fragment can carry
    # any object, and a subclass's ``__eq__``/``__bool__``/``__len__`` would run
    # here, before validation gets to report the value.
    raw = proxy_fragment.get("config_path")
    if type(raw) is str and raw == "":
        return {key: value for key, value in proxy_fragment.items() if key != "config_path"}
    return proxy_fragment


def _as_overlay(value: EnvOverlayResult | dict[str, Any] | None) -> EnvOverlayResult | None:
    """Normalize the ``env_overrides`` boundary.

    Callers that build a plain dict by hand (tests, mostly) keep working: the
    fragment is honored everywhere, but with no raw variables to measure the
    hint stays silent — attribution requires the overlay to come from
    ``collect_proxy_env_overrides``. A hand-built fragment is read as the
    environment, so an empty ``config_path`` in it is dropped the same way.
    """
    if value is None:
        return None
    if isinstance(value, EnvOverlayResult):
        return value
    return EnvOverlayResult(
        fragment=drop_empty_env_config_path(value), scoped={}, names={}, malformed=frozenset()
    )


class _MappingEnvSource(EnvSettingsSource):
    """``EnvSettingsSource`` reading a supplied mapping instead of the process.

    The one hook needed to ask settings what an arbitrary environment resolves
    to. Names are lower-cased here for the same reason settings lower-cases
    them: two spellings of one variable collapse into a single entry, last
    value at the first position, and that surviving position is what decides
    whether a mapping parent or a deeper child wins.
    """

    def __init__(self, settings_cls: type[BaseSettings], mapping: dict[str, str]) -> None:
        self._mapping = mapping
        super().__init__(settings_cls)
        guard_env_decode_depth(self)

    def _load_env_vars(self) -> Mapping[str, str | None]:
        return {key.lower(): value for key, value in self._mapping.items()}


def _settings_proxy_fragment(scoped: dict[str, str]) -> dict[str, Any]:
    """What settings resolves ``scoped`` to under ``proxy``, before validation.

    A settings source explodes, decodes and canonicalizes but does not
    validate, which is exactly the leniency the overlay needs: it carries
    fragments the config file completes.
    """
    # Imported here because `memtomem_stm.config` imports this module.
    from memtomem_stm.config import STMConfig

    fragment = _MappingEnvSource(STMConfig, scoped)().get("proxy")
    return drop_empty_env_config_path(fragment) if isinstance(fragment, dict) else {}


def env_settings_data(environ: Mapping[str, str]) -> dict[str, Any]:
    """What settings resolves *environ* to under ``STMConfig``, before validation.

    Folded, exploded and decoded as the environment source does it, so a
    ``null`` block is absent from the result and two spellings of one name
    resolve as settings resolves them. Raises ``SettingsError`` for a value
    the source cannot decode.
    """
    from memtomem_stm.config import STMConfig

    return dict(_MappingEnvSource(STMConfig, dict(environ))())


def _var_path(name: str) -> tuple[str, ...]:
    """The lower-cased variable name as a path under ``proxy``.

    Empty components are kept, not dropped: settings turns a doubled delimiter
    into an empty *key*, which is a real mapping entry
    (``…__UPSTREAM_SERVERS____PREFIX`` configures the server named "").

    The bare block name (``MEMTOMEM_STM_PROXY``, one JSON payload for the
    whole block, #840) is the empty path: it addresses the entire ``proxy``
    subtree, and the ordinary tuple-prefix comparisons place it at-or-above
    every location. It never COVERS a deeper variable, in either order —
    settings reads it as the base value that exploded variables deep-update —
    which ``_live_var_paths`` encodes explicitly.
    """
    if len(name) == len(_PROXY_ENV_BARE):
        return ()
    return tuple(name[len(_PROXY_ENV_PREFIX) :].split("__"))


def _live_var_paths(scoped: dict[str, str]) -> list[tuple[str, tuple[str, ...]]]:
    """The variables that still contributed something, in environment order.

    The proxy-scoped reading of ``live_env_paths``: settings resolves a mapping
    parent and a deeper child last-one-wins, so a variable whose path a LATER
    variable covers wrote nothing into the result. The bare block payload
    (empty path) is the exception — it is the base deeper variables
    deep-update, never a coverer.
    """
    entries = [(name, _var_path(name)) for name in scoped]
    non_covering = frozenset(name for name, path in entries if not path)
    return live_env_paths(entries, non_covering=non_covering)


def _fragment_for(scoped: dict[str, str], malformed: frozenset[str]) -> dict[str, Any]:
    """The overlay fragment for *scoped*, with malformed values kept raw.

    The one place the overlay pipeline lives: resolve the decodable variables
    with settings, then re-insert each malformed value as its raw string —
    but only where a later variable did not cover it, since re-inserting a
    value settings had already replaced would overwrite the payload that won
    with the string that lost. The collector calls this once for the full
    environment; ``_env_override_hint`` calls it per leave-one-out trial so
    every trial reproduces the pipeline exactly, malformed handling included.

    ``malformed`` is supplied by the caller (a per-variable fact — decoding
    is per-variable — computed once by ``collect_proxy_env_overrides``), so a
    trial does not re-probe every variable.
    """
    survivors = {k: v for k, v in scoped.items() if k not in malformed}
    try:
        fragment = _settings_proxy_fragment(survivors)
    except SettingsError:  # pragma: no cover - every undecodable value was removed
        logger.debug("Env overlay rebuild failed after dropping malformed values")
        fragment = {}
    if malformed:
        live = {name for name, _ in _live_var_paths(scoped)}
        for name in scoped:  # environment order, matching settings
            if name in malformed and name in live:
                _insert_raw(fragment, _var_path(name), scoped[name])
    return fragment


def _insert_raw(fragment: dict[str, Any], path: tuple[str, ...], raw: str) -> None:
    """Put an undecodable value back at its path, as the raw string.

    The empty path (a malformed bare ``MEMTOMEM_STM_PROXY`` payload) has no
    slot in a dict fragment — the raw string would BE the whole subtree — so
    it is skipped here; ``collect_proxy_env_overrides`` warns about it once.
    The server itself refuses to start on that value (``STMConfig()`` raises
    ``SettingsError``), so the overlay never diverges from a running config.
    """
    if not path:
        return
    cursor: dict[str, Any] = fragment
    for part in path[:-1]:
        existing = cursor.get(part, _MISSING)
        if existing is not _MISSING and not isinstance(existing, dict):
            # A parent variable supplied a non-mapping; settings does not let a
            # deeper one resurrect a mapping over it, so neither does this.
            return
        if not isinstance(existing, dict):
            existing = {}
            cursor[part] = existing
        cursor = existing
    cursor[path[-1]] = raw


def collect_proxy_env_overrides(environ: dict[str, str] | None = None) -> EnvOverlayResult:
    """Resolve ``MEMTOMEM_STM_PROXY__*`` env vars into an overlay.

    The ``fragment`` is layered on top of the JSON config file so the
    documented precedence (env > file > defaults) holds end-to-end. Without
    this, the file-load path in ``server.py`` would clobber every env-set
    field (``MEMTOMEM_STM_PROXY__ENABLED`` included — the file load is
    unconditional; env wins purely through this overlay).

    The resolution itself is pydantic-settings' own: prefix matching, case
    folding, ``__`` explosion, complex-field JSON decoding, field-key
    canonicalization and its container boundary, and parent/child ordering all
    come from an ``EnvSettingsSource``, not from a reimplementation of it. Five
    review rounds of #836 each found a fresh divergence between the two, all
    from the same root cause; asking settings is how that class closes (#837).

    One thing stays this module's own, because a settings source does not do
    it: a **malformed** complex value makes the source raise, while here it
    has to survive as the raw string and reach ``model_validate``, which names
    the field (see ``_fragment_for``). Substituting a default would be the
    silent degrade this module exists to prevent. Decoding is per-variable, so
    a variable that fails ON ITS OWN is a culprit and one that parses alone
    cannot be: settings stays the oracle even for attributing its own error.

    The raw sides of the result exist for ``_env_override_hint``, which
    attributes a later validation failure by re-measuring the environment
    rather than by provenance inference (#843).
    """
    env = environ if environ is not None else dict(os.environ)
    # Lowercase both sides rather than upper-casing the name: settings
    # lowercases, and the two are not inverses. `MEMTOMEM_ſTM_PROXY__…`
    # upper-cases onto the prefix (U+017F → "S") while settings, which never
    # upper-cases, ignores the variable entirely.
    prefix = _PROXY_ENV_PREFIX.lower()
    bare = _PROXY_ENV_BARE.lower()
    scoped: dict[str, str] = {}
    names: dict[str, str] = {}
    for key, val in env.items():
        lowered_key = key.lower()
        # The bare block name is honored by settings as one JSON payload for
        # the whole proxy block (#840); requiring the delimiter dropped it,
        # so with a file present the file silently won over a variable the
        # server honors. Exact match only: `MEMTOMEM_STM_PROXYX` is neither.
        if lowered_key == bare or lowered_key.startswith(prefix):
            # Case-equivalent spellings collapse the same way the values do:
            # last one wins, so the rendered name is the spelling that
            # supplied the surviving value.
            scoped[lowered_key] = val
            names[lowered_key] = key
    if not scoped:
        return EnvOverlayResult(fragment={}, scoped={}, names={}, malformed=frozenset())

    rejected: frozenset[str] = frozenset()
    try:
        fragment = _settings_proxy_fragment(scoped)
        malformed: frozenset[str] = frozenset()
        if bare in scoped:
            decoded_bare = json.loads(scoped[bare])  # decodable, or settings had raised
            if decoded_bare is not None and not isinstance(decoded_bare, dict):
                # `[]`, a string, a number: settings decodes it, validation
                # rejects the server outright — while the overlay would
                # silently resolve to nothing and let diagnostics describe a
                # config that cannot start. (`null` IS consistent: settings
                # falls back to the field default, which is exactly what an
                # empty overlay expresses.)
                logger.warning(
                    "Ignoring non-object %s payload (%s) — the server itself "
                    "rejects this environment at startup",
                    names[bare],
                    type(decoded_bare).__name__,
                )
                rejected = frozenset({names[bare]})
    except SettingsError:
        errors = {name: _decode_error(name, scoped[name]) for name in scoped}
        malformed = frozenset(name for name, error in errors.items() if error is not None)
        too_deep = frozenset(
            name
            for name, error in errors.items()
            if error is not None and env_error_is_too_deep(error)
        )
        if bare in malformed and any(name == bare for name, _ in _live_var_paths(scoped)):
            # No dict slot can carry the raw string for the WHOLE block, so
            # the overlay cannot keep it the way it keeps deeper malformed
            # values. The server refuses to start on it (`STMConfig()`
            # raises), so this warning is the CLI-side diagnostic.
            logger.warning(
                "Ignoring malformed %s payload (%s) — the server "
                "itself rejects this environment at startup",
                names[bare],
                "nested too deeply to parse" if bare in too_deep else "not valid JSON",
            )
            rejected = frozenset({names[bare]})
        fragment = _fragment_for(scoped, malformed)
        return EnvOverlayResult(
            fragment=fragment,
            scoped=scoped,
            names=names,
            malformed=malformed,
            rejected=rejected,
            too_deep=too_deep,
        )
    return EnvOverlayResult(
        fragment=fragment, scoped=scoped, names=names, malformed=malformed, rejected=rejected
    )


def _rejected_env_error(overlay: EnvOverlayResult | None) -> str | None:
    """Why a caller must not act on this overlay, or ``None``.

    An overlay that dropped the operator's whole proxy block resolves to the
    same empty fragment as an unset environment, and every load then returns a
    config built from the file and the defaults — one the operator did not
    choose. The server refuses to start on that environment, so a command that
    is about to WRITE somewhere the config names has to see it too.

    Names only, never values: this string reaches an operator's terminal and a
    ``--json`` document, and the payload it describes is the kind of place a
    credential gets pasted.
    """
    if overlay is None or not overlay.rejected:
        return None
    too_deep = {overlay.names[name] for name in overlay.too_deep if name in overlay.names}
    if overlay.rejected <= too_deep:
        reason = "is nested too deeply to parse"
    else:
        reason = "could not be decoded as a proxy config object"
    return f"{', '.join(sorted(overlay.rejected))} {reason} and was ignored entirely"


def _decode_error(name: str, value: str) -> SettingsError | None:
    """Why settings refuses to decode this variable alone, or ``None``."""
    try:
        _settings_proxy_fragment({name: value})
    except SettingsError as exc:
        return exc
    return None


def _deep_merge(base: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge *overrides* on top of *base*; returns a new dict."""
    out = dict(base)
    for k, v in overrides.items():
        existing = out.get(k)
        if isinstance(v, dict) and isinstance(existing, dict):
            out[k] = _deep_merge(existing, v)
        else:
            out[k] = v
    return out


# What a path operation raises when the path itself is the problem: OSError for
# anything the OS refuses, RuntimeError for an unknown ``~user`` or no home (and
# a symlink loop under 3.12's ``resolve()``), ValueError for an embedded NUL.
_PATH_ERRORS = (OSError, RuntimeError, ValueError)

# Windows' ERROR_INVALID_NAME: the path holds a character no Windows file name
# may contain (a control character, ``:`` past the drive, ...). Raised as a
# plain OSError (EINVAL), but it means no such file can exist.
_WINERROR_INVALID_NAME = 123


def _examine_config_path(expanded: Path) -> tuple[bool, Exception | None]:
    """``(present, error)`` for an expanded config path, asked of the OS as written.

    ``present`` is whether ``os.stat`` reached a file; "no such entry"
    (``FileNotFoundError`` / ``NotADirectoryError``, which a dangling symlink and
    a file ancestor raise, and on Windows a name no file may have) is absence,
    not an error. Anything else that stops the path being examined is the
    ``error``, for the caller to report as unreadable. Nothing here normalizes
    the path (#1638).
    """
    try:
        os.stat(expanded)
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError as exc:
        if getattr(exc, "winerror", None) == _WINERROR_INVALID_NAME:
            return False, None
        return False, exc
    except (RuntimeError, ValueError) as exc:
        return False, exc
    return True, None


# Symlinks the walk below follows before it reports a loop, like the OS's own
# bound on symlink traversal (40 on Linux; macOS uses 32).
_MAX_LINK_STEPS = 40


def _unreachable_parent_step(expanded: Path) -> OSError | None:
    """The OS's error for a ``..`` of *expanded* it cannot step through, else ``None``.

    For a spelling ``_examine_config_path`` found absent. Non-strict
    ``Path.resolve()`` drops a ``..`` lexically once a component before it
    cannot be reached (missing, a file, a directory without search
    permission), also inside the target of a dangling symlink it follows. The
    spelling then resolves to a file the OS never reaches through it, which the
    CLI would read and write while the server reads the path as missing (#1719).

    Every judgement is an OS call on a prefix of the spelling as written: each
    ``..`` is stepped through by ``os.stat`` of the prefix ending in it, and a
    dangling symlink (``os.stat`` through it finds no entry) has its target
    spliced in, the way ``resolve()`` follows it; any other refusal of a link
    (``ELOOP``, ``EACCES``) is the OS's answer, returned as is.

    From ``_cli_config_reading`` only ``FileNotFoundError`` and
    ``NotADirectoryError`` come back: the OS walks a path left to right, so
    when it answers ENOENT or ENOTDIR for the whole spelling no prefix can
    answer EACCES or ELOOP (those already fail ``_examine_config_path``). The
    other branches guard a direct call and a path that changes mid-walk.

    Always ``None`` on Windows: Win32 normalizes ``..`` lexically before it
    looks anything up, so ``resolve()`` already reads such a spelling as the OS
    does, and a stat of ``missing\\sub\\..`` would refuse a file ``init``
    can create. Extended-length (``\\\\?\\``) paths skip that normalization
    and are not examined. Never raises.
    """
    if sys.platform == "win32":
        return None
    try:
        parts = list(expanded.parts)
        links = 0
        i = 0
        while i < len(parts):
            prefix = Path(*parts[: i + 1])
            if parts[i] == "..":
                try:
                    os.stat(prefix)
                except OSError as exc:
                    return exc
            elif os.path.islink(prefix):
                try:
                    os.stat(prefix)
                except (FileNotFoundError, NotADirectoryError):
                    links += 1
                    if links > _MAX_LINK_STEPS:
                        return OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(expanded))
                    target = prefix.parent / os.readlink(prefix)
                    parts = [*target.parts, *parts[i + 1 :]]
                    i = 0
                    continue
                except OSError as exc:
                    # The OS refuses this link outright (ELOOP past its own
                    # symlink limit, EACCES): splicing a target in would walk
                    # a path the OS never takes.
                    return exc
            i += 1
    except OSError as exc:  # ``readlink`` of a link removed mid-walk
        return exc
    except ValueError:  # an embedded NUL: ``_examine_config_path`` reports it
        return None
    return None


def _examine_config_spelling(path: Path) -> tuple[Path, Path, bool, Exception | None]:
    """``(expanded, shown, present, error)`` for a configured config *path*.

    The one reading of a config path that the runtime load and
    ``mms config validate`` share, so the validator cannot pass a spelling the
    server treats differently (#1638). ``expanded`` is what to stat and read;
    ``shown`` is what to name in messages (resolved only once the OS reached
    the file, and *path* as configured when it could not even be expanded:
    ``absolute()`` of an unexpanded ``~user/...`` would invent a path under the
    working directory). ``present`` and ``error`` are as in
    ``_examine_config_path``, with an expansion failure as the ``error``.
    """
    try:
        expanded = path.expanduser()
    except _PATH_ERRORS as exc:
        return path, path, False, exc
    present, error = _examine_config_path(expanded)
    return expanded, _display_path(expanded, resolve=present), present, error


def _display_path(path: Path, *, resolve: bool = True) -> Path:
    """The spelling of *path* for a log line; never raises, never to be opened.

    ``resolve=True`` gives the canonical spelling, falling back to
    ``absolute()`` and then *path* itself. Pass ``resolve=False`` for a path
    the OS could not examine: ``resolve()`` drops a ``..`` after a component
    the OS could not traverse, and would name a file the spelling never reached.
    """
    for spell in (Path.resolve, Path.absolute) if resolve else (Path.absolute,):
        try:
            return spell(path)
        except _PATH_ERRORS:
            continue
    return path


def _permissive_mode(resolved: Path) -> int | None:
    """Mode bits of *resolved* when it is group/world-accessible, else ``None``.

    Shared by the load path and ``mms config validate`` so the two warnings
    can't drift apart. ``None`` also covers a failed ``stat`` (best-effort).
    """
    try:
        mode = resolved.stat().st_mode & 0o777
    except OSError:
        return None
    return mode if mode & 0o077 else None


def _has_annotation_policy(data: dict[str, Any]) -> bool:
    """Whether a raw config dict explicitly sets ``cache.tool_annotation_policy``.

    Shared by the load path and ``mms config validate`` so the two
    missing-policy advisories can't drift apart. A non-dict ``cache`` value
    counts as unset — validation will reject it separately.
    """
    cache = data.get("cache")
    return isinstance(cache, dict) and "tool_annotation_policy" in cache


def _upstream_inert_state(
    data: dict[str, Any], *, enabled: bool
) -> Literal["default", "explicit"] | None:
    """Whether configured upstreams are inert because the proxy is disabled.

    Upstream tools are only registered when ``proxy.enabled`` is true, so a
    disabled proxy with a populated ``upstream_servers`` advertises nothing to
    MCP clients while every direct probe of those servers still succeeds
    (#831). Shared by the load path, ``mms config validate`` and ``mms
    doctor`` so the three advisories can't drift apart.

    Returns ``None`` when there is nothing to say (proxy enabled, or no
    upstreams), ``"explicit"`` when the config states ``enabled`` itself — an
    operator choosing control-only mode — and ``"default"`` when the key is
    absent and the silent ``False`` default is what disabled the proxy.

    ``enabled`` is passed in from the *validated* model rather than read off
    ``data`` so env-string coercion ("0", "false") can't make the callers
    disagree with the runtime.
    """
    if enabled:
        return None
    servers = data.get("upstream_servers")
    if not isinstance(servers, dict) or not servers:
        return None
    return "explicit" if "enabled" in data else "default"


def model_upstream_inert_state(config: ProxyConfig) -> Literal["default", "explicit"] | None:
    """:func:`_upstream_inert_state` for a config with no raw dict behind it.

    The server's env-only startup keeps the ``STMConfig`` pydantic-settings
    parse instead of rebuilding from the overlay (see
    ``_apply_proxy_file_config``), so the only record of whether ``enabled``
    was *stated* is ``model_fields_set`` — the same signal the #288 surfacing
    advisory reads.
    """
    if config.enabled or not config.upstream_servers:
        return None
    return "explicit" if "enabled" in config.model_fields_set else "default"


def warn_if_upstreams_inert(
    state: Literal["default", "explicit"] | None,
    count: int,
    resolved: Path,
    *,
    logger_: logging.Logger,
) -> None:
    """Log the "#288 inert config" advisory for the upstream half (#831).

    One emitter for every path that can reach this state — the file load, the
    env-only load, and the server's missing-file no-swap — so the wording
    can't drift between the shapes that have a config file to inspect and the
    one that doesn't.

    The message says the gate is *applied at startup* because this also runs
    under ``ProxyConfigLoader``'s hot reload, where tool registration is
    already done: flipping a running proxy to ``enabled: false`` does not
    unadvertise anything until the next start, so an unqualified "will not be
    advertised" would be a false operational signal there.
    """
    if not state:
        return
    logger_.warning(
        "Proxy config %s configures %d upstream server(s) but the proxy is "
        "disabled%s — the upstream configuration is present but inert; the gate is "
        "applied at startup, so upstream tools are not advertised to MCP clients until "
        'it is true. Add "enabled": true (or remove upstream_servers) to silence.',
        _disp(str(resolved)),
        count,
        " explicitly" if state == "explicit" else ' ("enabled" is unset and defaults to false)',
    )


def validation_error_summary(exc: ValidationError) -> str:
    """``loc (type)`` for each error, joined — never the offending value.

    Both ``input_value=`` (what ``str(exc)`` embeds) and the rendered ``msg``
    can carry the value that failed validation, so neither is used. Callers:
    the config-load path below and ``stm_admin``'s action-parameter errors, which
    reach an MCP client, the CLI's config reads and upstream probes
    (``health``, ``doctor``, ``add --validate``, ``init``), and the ``~/.mms``
    state loaders, whose ``CorruptedConfig`` the ``mms`` commands print.

    A location is not only schema: pydantic puts the dict key of the failing
    entry in it. For these callers the keys are config key names (such as
    server, env variable, header or tool names), the MCP client's own
    parameter keys, or, on the probe's ``invalid server response`` line, keys
    the upstream wrote. A config or parameter key is not a configured value
    (#1085). An upstream's key can be a value it was sent, so the probe passes
    its line through ``cli/proxy.py:_sanitize_probe_error``. A caller
    that validates data keyed by secrets must not use this helper;
    ``utils/redact.py:exception_summary`` renders error types only.
    """
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        loc = ".".join(str(part) for part in err["loc"])
        parts.append(f"{loc} ({err['type']})" if loc else err["type"])
    return "; ".join(parts)


class _ConfigRootTypeError(ValueError):
    """The config file parsed, but its root is not a JSON object.

    Raised by the loader itself, so its text is STM's and names only the type.
    """

    def __init__(self, root: object) -> None:
        super().__init__(f"config root must be a JSON object, got {type(root).__name__}")


def config_load_error_summary(exc: Exception) -> str:
    """A config-load failure rendered from known values only.

    The one renderer for every reader of a failed load: ``ConfigLoadResult``
    (``error`` / ``env_error``, which reach ``status`` / ``list`` / ``health``
    / ``doctor`` and the MCP client via ``stm_proxy_health``) and the
    loader's own warning lines (#1087, #1089). None of them may echo config
    *values*, and pydantic smuggles them in two ways: ``input_value=...``
    (dropped via ``include_input=False``) and the rendered ``msg`` of a custom
    model-validator — e.g. the duplicate-prefix check embeds the prefix
    string, which is the secret itself if someone typos a token into a
    ``prefix`` field. So a ``ValidationError`` renders as ``loc`` + the
    machine-readable ``type`` code (``dict_type`` / ``value_error`` /
    ``missing`` …), never ``msg``.

    The rest render from fields STM knows the shape of: a
    ``json.JSONDecodeError`` as its position only (the pure-Python scanner
    quotes the offending character into ``msg``), the non-object root as
    STM's own text, and anything else (``OSError``, ``UnicodeDecodeError``,
    …) as its type name, since their messages carry a path or the offending
    bytes. The full detail is ``mms config validate``'s job.
    """
    if isinstance(exc, ValidationError):
        summary = validation_error_summary(exc)
        return f"{exc.error_count()} validation error(s): {summary}"
    if isinstance(exc, json.JSONDecodeError):
        return f"JSONDecodeError (line {exc.lineno} column {exc.colno})"
    if isinstance(exc, _ConfigRootTypeError):
        return str(exc)
    return exception_summary(exc)


_AMBIENT_VALIDATION_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
"""Process-env inputs ``ProxyConfig`` validation itself reads.

``LLMCompressorConfig._require_api_key_for_hosted_providers`` consults these
(stripped), so the same config dict can validate differently as they come and
go. The hint memo key includes their presence so a cached attribution never
outlives the validation behavior it measured; a drift-guard test pins that
each listed var actually affects validation.
"""

_ErrorKey = tuple[tuple[Any, ...], str, str]

_hint_memo: dict[str, str] = {}


def _error_key(e: ErrorDetails) -> _ErrorKey:
    return (tuple(e.get("loc", ())), str(e.get("type", "")), str(e.get("msg", "")))


def _error_template(key: _ErrorKey) -> _ErrorKey:
    """The error key with value-shaped tokens masked out of the message.

    Validator messages are format strings embedding the offending values
    (``reconnect_delay_seconds (40.0) must be <= …``), so two firings of the
    SAME check differ only in those tokens, while two DISTINCT checks that
    share ``(loc, type)`` — model validators raising ``ValueError`` at the
    same model — keep different wording. Masking numbers and quoted strings
    recovers the check's identity without knowing the schema; two distinct
    checks whose wording differs only in values would be conflated, which is
    accepted (the masking is syntactic, never a re-derivation of validator
    semantics).
    """
    loc, typ, msg = key
    msg = re.sub(r"'[^']*'", "'#'", msg)
    msg = re.sub(r"-?\d+(?:\.\d+)?", "#", msg)
    return (loc, typ, msg)


def _validation_error_keys(data: dict[str, Any] | None) -> frozenset[_ErrorKey]:
    """Error keys *data* reproduces ON ITS OWN under the lenient validation.

    Used for both directions of the differential probe: the file alone
    (empty when there is no file — every failure is env-caused) and the env
    overlay alone. A non-pydantic failure attributes nothing.
    """
    if data is None:
        return frozenset()
    try:
        ProxyConfig.model_validate(data)
    except ValidationError as exc:
        return frozenset(_error_key(e) for e in exc.errors())
    except Exception:
        return frozenset()
    return frozenset()


def _overlay_value_at(fragment: dict[str, Any], loc: tuple[Any, ...]) -> Any:
    """The overlay's value at *loc*, walking the resolved fragment.

    Returns the replacing non-dict when the walk dead-ends on one (an env
    string clobbered a container the model expected — the env still supplied
    whatever sits under *loc*), and ``_MISSING`` when the overlay never
    touched the path. Integer loc parts (list indices) match nothing in a
    dict fragment except through a non-dict dead-end above them.
    """
    node: Any = fragment
    for part in loc:
        if not isinstance(node, dict):
            return node
        if part in node:
            node = node[part]
        elif str(part) in node:
            node = node[str(part)]
        else:
            return _MISSING
    return node


def _hint_memo_key(
    overlay: EnvOverlayResult,
    file_data: dict[str, Any] | None,
    merged_errors: list[ErrorDetails],
) -> str:
    """Digest of everything attribution depends on.

    ``scoped`` items in INSERTION order — environment order affects
    parent/child resolution, so sorting would collapse environments that
    resolve differently. ``names`` is included so a respelled variable
    re-renders. Hashed so raw (possibly secret-bearing) values are not
    retained in the cache key.
    """
    ambient = tuple(
        (name, bool(os.environ.get(name, "").strip())) for name in _AMBIENT_VALIDATION_VARS
    )
    payload = repr(
        (
            tuple(overlay.scoped.items()),
            tuple(overlay.names.items()),
            tuple(sorted(overlay.malformed)),
            overlay.fragment,  # normally f(scoped), but the carrier is only
            # shallowly frozen and constructible by hand; attribution reads
            # the fragment directly, so it is part of the identity
            file_data,
            tuple(_error_key(e) for e in merged_errors),
            ambient,
        )
    )
    return hashlib.sha256(payload.encode("utf-8", "surrogatepass")).hexdigest()


def _env_override_hint(
    exc: Exception,
    env_overrides: EnvOverlayResult | dict[str, Any] | None,
    file_data: dict[str, Any] | None = None,
) -> str:
    """Name the env var(s) implicated in a config ValidationError.

    A broken ``MEMTOMEM_STM_PROXY__*`` value fails validation of the MERGED
    config, and the load falls back to defaults with a single warning —
    without this hint the operator sees "Failed to parse proxy config <file>"
    and debugs the FILE while the file is fine. (Fallback semantics are
    unchanged: this only improves the warning.)

    Attribution is by MEASUREMENT, not provenance inference (#843): a
    variable is implicated in an error exactly when removing that one
    variable and re-resolving the WHOLE remaining environment — settings
    itself, then the same merge and validation the caller ran — makes that
    error disappear without confounds. Only variable names the operator
    actually set are ever rendered (in their original spelling), so the hint
    cannot synthesize a name or echo a payload-internal mapping key.

    Per error, in order:

    1. **File pre-filter**: an error whose ``(loc, type, msg)`` the file
       reproduces on its own is file-caused and skipped — unless the overlay
       supplies the value at ``loc``, in which case the file's reproduction
       is about a value the merged config does not even hold (file ``-5`` vs
       env ``-6`` yield the identical gt-violation key) and measurement
       proceeds.
    2. **Clean implication**: removing the variable clears the error — where
       "clears" excludes the same validator re-firing at the same non-root
       loc with different embedded values (a mutation, not a clearing; root
       errors keep full-key identity because distinct validators share
       ``value_error`` there and only the message tells them apart). A trial
       that clears the error while genuinely REVEALING other errors proves
       nothing by itself — pydantic masks model validators behind new field
       errors, and raise-and-stop root validators surface the next error in
       line, so a repairing variable looks exactly like a causer. Such a
       confounded trial implicates only when the variable's own fragment,
       validated alone WITHOUT the file, reproduces the error (file-free on
       purpose: a single-variable overlay merged with the file is the merged
       config, which reproduces everything vacuously).
    3. **Fallbacks** when no variable is cleanly implicated:
       an error the file does NOT reproduce is certainly env-caused —
       variables below the loc (below the parent entry for ``missing``; a
       root error relates to all) are named, and a variable ABOVE it only
       with supply evidence: its own fragment holds the loc, and for a value
       error holds the very value the merged config complains about, so a
       shadowed different value or a sibling-only aggregate stays out;
       swap-only clearers are excluded, and a no-op removal (two variables
       supplying the same failing value) additionally needs its fragment to
       reproduce the error alone. An error the file DOES reproduce names
       only variables supplying the merged value at the loc as an observable
       non-dict overwrite.

    Documented no-hint corners (adjudicated in #843's plan review): a root
    error the file reproduces identically stays file-attributed even when an
    env payload shadows the file with the same broken content — at
    ``loc=()`` the shadower is indistinguishable from an innocent variable,
    and diagnosis converges sequentially (fix the file; a still-broken
    overlay then attributes cleanly). Likewise an env value that only
    changes the file's own aggregated root message may go unnamed rather
    than risk naming a repairer. And a shadowed value that is the coerced
    TWIN of the survivor (a payload's numeric ``-5`` under a deeper
    ``"-5"``) is not recognized as the same supply — key-level measurement
    cannot see pydantic coercion without re-deriving the schema, the class
    #842 closed — so the survivor is named and the twin surfaces on the
    next load.

    Trials are memoized (size-1, keyed on everything attribution reads)
    because a failed hot reload re-runs this warning every poll. Settings
    RESOLUTIONS stay linear in the live-variable count (the pinned bound);
    per-trial bookkeeping (`_live_var_paths` inside malformed rebuilds) is
    quadratic in variables but constant-factor cheap.
    """
    overlay = _as_overlay(env_overrides)
    if overlay is None or not overlay.fragment or not isinstance(exc, ValidationError):
        return ""
    if not overlay.scoped:
        return ""  # hand-built overlay: fragment honored, nothing to measure
    merged_errors = exc.errors()
    # The fragment nests one level per ``__`` segment of a variable name, and
    # the measuring below walks it recursively. The hint is only a suffix on a
    # warning, so running out of stack here names nothing instead of replacing
    # the load's own failure with a traceback.
    try:
        memo_key = _hint_memo_key(overlay, file_data, merged_errors)
        cached = _hint_memo.get(memo_key)
        if cached is not None:
            return cached
        hint = _attribute_env_overrides(overlay, merged_errors, file_data)
    except RecursionError:
        logger.debug("Env override hint skipped: recursion limit reached")
        return ""
    _hint_memo.clear()  # size-1: the loader retries one failing state
    _hint_memo[memo_key] = hint
    return hint


def _attribute_env_overrides(
    overlay: EnvOverlayResult,
    merged_errors: list[ErrorDetails],
    file_data: dict[str, Any] | None,
) -> str:
    """Leave-one-out attribution over the live variables. See the hint."""
    scoped = overlay.scoped
    fragment = overlay.fragment
    merged_keys = frozenset(_error_key(e) for e in merged_errors)
    file_alone_keys = _validation_error_keys(file_data)
    merged_data = _deep_merge(file_data, fragment) if file_data is not None else fragment
    live = _live_var_paths(scoped)

    # One trial per live variable: the config without it. A variable a later
    # one covered is not live — it contributed nothing, and its value
    # resurfaces naturally inside the trial that removes the coverer.
    trials: dict[str, tuple[frozenset[_ErrorKey], dict[str, Any]] | None] = {}
    for name, _path in live:
        remaining = {k: v for k, v in scoped.items() if k != name}
        trial_fragment = _fragment_for(remaining, overlay.malformed - {name}) if remaining else {}
        trial_data = (
            _deep_merge(file_data, trial_fragment) if file_data is not None else trial_fragment
        )
        try:
            ProxyConfig.model_validate(trial_data)
        except ValidationError as trial_exc:
            trials[name] = (frozenset(_error_key(e) for e in trial_exc.errors()), trial_data)
        except Exception:  # non-pydantic: no attribution from this trial
            trials[name] = None
        else:
            trials[name] = (frozenset(), trial_data)

    # Lazy per-variable sufficiency probes: what one variable ALONE resolves
    # to, and what that fragment reproduces WITHOUT the file. Every place a
    # removal trial is ambiguous — it revealed other errors, or it changed
    # nothing because a sibling supplies the same value — asks these instead
    # of any whole-overlay, ancestry, or file-merged fact, which two
    # diff-review rounds showed over-attribute (a repair-only sibling, an
    # empty ancestor payload, a file error inherited into the probe: for a
    # single-variable overlay a file-merged probe IS the merged config, so it
    # reproduces every error vacuously).
    solo_fragments: dict[str, dict[str, Any]] = {}
    solo_keys: dict[str, frozenset[_ErrorKey]] = {}

    def _solo_fragment(name: str) -> dict[str, Any]:
        if name not in solo_fragments:
            solo_fragments[name] = _fragment_for({name: scoped[name]}, overlay.malformed & {name})
        return solo_fragments[name]

    def _solo_keys(name: str) -> frozenset[_ErrorKey]:
        if name not in solo_keys:
            solo_keys[name] = _validation_error_keys(_solo_fragment(name))
        return solo_keys[name]

    solo_with_file_keys: dict[str, frozenset[_ErrorKey]] = {}

    def _solo_with_file_keys(name: str) -> frozenset[_ErrorKey]:
        # The candidate's fragment completed by the file — the probe for an
        # env-internal swap, where the file's half of an entry (its prefix)
        # is needed before the failing validator even runs. Never consulted
        # for a repair-shaped reveal, where it would be vacuous: reveals of
        # file-alone keys with a single live variable make this probe the
        # merged config itself.
        if name not in solo_with_file_keys:
            frag = _solo_fragment(name)
            data = _deep_merge(file_data, frag) if file_data is not None else frag
            solo_with_file_keys[name] = _validation_error_keys(data)
        return solo_with_file_keys[name]

    implicated: set[str] = set()
    for err in merged_errors:
        key = _error_key(err)
        key_template = _error_template(key)
        loc = tuple(err.get("loc", ()))
        loc_strs = tuple(str(part) for part in loc)
        overlay_at_loc = _overlay_value_at(fragment, loc) if loc else _MISSING
        reaches = overlay_at_loc is not _MISSING
        if key in file_alone_keys and not reaches:
            continue  # exclusively file-caused

        def _solo_causes(name: str, revealed: frozenset[_ErrorKey]) -> bool:
            # Candidate-specific evidence for a confounded trial: the
            # variable's own fragment reproduces this error. Which probe
            # depends on the reveal's shape — a reveal containing a
            # file-alone key is repair-shaped, and the evidence must be
            # FILE-FREE (a repairing variable's file-merged probe is the
            # merged config itself and reproduces everything vacuously);
            # a purely env-internal reveal means at least two live variables
            # are interacting, and the probe may borrow the file's half of
            # the entry (the prefix that lets the failing validator run).
            if any(r in file_alone_keys for r in revealed):
                solo = _solo_keys(name)
                if key in solo:
                    return True
                # One escalation (diff review R6): when the file-free probe
                # could not even RUN the failing check — it fails with
                # ``missing`` errors on this error's own branch, the entry
                # fields the file supplies — AND the candidate supplies a
                # field this error's message names, complete with the file
                # and ask again. The field-name gate is what separates a
                # causer (its ``reconnect_delay_seconds`` is in the message
                # comparing reconnect to its maximum) from a repairer whose
                # contribution the failing check never reads (R5's
                # ``max_reconnect_delay_seconds`` under a call-timeout
                # message); validator messages conventionally name the
                # fields they compare, and a message that does not keeps the
                # variable unnamed — the fail-safe direction. Root errors
                # never escalate: for them the file-completed probe of a
                # lone variable is the merged config itself.
                blocked = bool(loc) and any(
                    r[1] == "missing" and (r[0][: len(loc)] == loc or loc[: len(r[0])] == r[0])
                    for r in solo
                )
                if not blocked:
                    return False
                supplied = _overlay_value_at(_solo_fragment(name), loc)
                names_under: set[str] = set()
                stack = [supplied]
                while stack:
                    node = stack.pop()
                    if isinstance(node, dict):
                        for k, v in node.items():
                            names_under.add(str(k))
                            stack.append(v)
                if not any(re.search(rf"\b{re.escape(field)}\b", key[2]) for field in names_under):
                    return False
                return key in _solo_with_file_keys(name)
            return key in _solo_with_file_keys(name)

        clean: set[str] = set()
        swapped: set[str] = set()
        noops: set[str] = set()
        for name, path in live:
            trial = trials[name]
            if trial is None:
                continue
            trial_keys, trial_data = trial
            if trial_data == merged_data:
                noops.add(name)  # removal changed nothing observable
                continue
            if key in trial_keys:
                continue  # removal did not clear this error
            if loc and any(_error_template(r) == key_template for r in trial_keys):
                # The same CHECK re-fired at the same non-root loc with
                # different embedded values: the error MUTATED, it did not
                # clear — a contextual pair like head_chars/min_head_chars
                # would otherwise read as cleared-plus-revealed in both
                # directions and nobody would be named (diff review R3).
                # Check identity is the masked message template, not
                # (loc, type): one model validator can hold several distinct
                # checks that all raise ``value_error`` at the same loc, and
                # a repair that exposes the NEXT check must not read as a
                # mutation of the first (diff review R5). Root errors keep
                # full-key identity throughout.
                continue
            revealed = {
                r
                for r in trial_keys - merged_keys
                if not (r[0] and any(_error_template(m) == _error_template(r) for m in merged_keys))
            }
            if revealed and not _solo_causes(name, frozenset(revealed)):
                # The removal did not just clear the error, it swapped it for
                # others: pydantic masks model validators behind new field
                # errors, and raise-and-stop root validators surface the next
                # error at the same loc — the disappearance proves nothing by
                # itself (a repairing variable looks exactly like this). Only
                # a variable that reproduces the error on its own is a
                # causer here.
                swapped.add(name)
                continue
            clean.add(name)
        if clean:
            implicated.update(clean)
            continue

        def _ancestor_supplies(name: str) -> bool:
            # Candidate-specific supply evidence for a variable ABOVE the
            # error's path (diff review R3): its own fragment must hold the
            # loc — and for a value error, hold the very value the merged
            # config complains about, so a payload whose different broken
            # value merely shares the generic error key stays out (fixing
            # the merged value first is the sequential diagnosis).
            if err.get("type") == "missing":
                target = loc[:-1]
                return bool(target) and (
                    _overlay_value_at(_solo_fragment(name), target) is not _MISSING
                )
            solo_at = _overlay_value_at(_solo_fragment(name), loc)
            return solo_at is not _MISSING and solo_at == _overlay_value_at(merged_data, loc)

        if key not in file_alone_keys:
            # Certainly env-caused, but no single removal was cleanly
            # implicating (overdetermined among env vars, mutated in every
            # trial, or masked in every trial): coarse path attribution,
            # excluding swap-only clearers; a variable BELOW the loc supplied
            # part of the failing subtree, while one ABOVE it needs the
            # supply evidence (an aggregate holding only a sibling entry is
            # an ancestor but not a cause); a no-op removal additionally
            # needs its fragment to reproduce the error alone (two variables
            # supplying the same failing value make every single removal a
            # no-op; an empty ancestor payload reproduces nothing).
            rel = loc_strs[:-1] if err.get("type") == "missing" else loc_strs
            for name, path in live:
                if name in swapped or (name in noops and key not in _solo_keys(name)):
                    continue
                trial = trials[name]
                if trial is not None and key in trial[0] and key not in _solo_keys(name):
                    # The EXACT error survived this variable's removal and the
                    # variable alone reproduces nothing: a bystander that
                    # merely shares the failing subtree (an unrelated timeout
                    # beside the reconnect pair, diff review R4). Variables
                    # whose removal mutated the error stay, as do exact
                    # survivors with solo evidence (same-value
                    # overdetermination).
                    continue
                below = path[: len(rel)] == rel
                above = rel[: len(path)] == path
                if not (below or above):
                    continue
                if not below and loc and not _ancestor_supplies(name):
                    continue
                implicated.add(name)
        elif reaches and not isinstance(overlay_at_loc, dict):
            # File/env overdetermination that passed the pre-filter: name
            # only variables whose OWN fragment supplies the merged value at
            # the loc (file `-5` beside env `-6` — or the identical `-5`),
            # never one that merely sits above it; only observable non-dict
            # overwrites at the loc qualify at all.
            for name, path in live:
                if loc_strs[: len(path)] != path:
                    continue
                if not _ancestor_supplies(name):
                    continue
                implicated.add(name)
    if not implicated:
        return ""
    rendered = sorted(_disp(overlay.names.get(name, name.upper())) for name in implicated)
    return " (env override(s) implicated: " + ", ".join(rendered) + ")"


def live_env_paths(
    entries: list[tuple[str, tuple[str, ...]]],
    *,
    non_covering: frozenset[str] = frozenset(),
) -> list[tuple[str, tuple[str, ...]]]:
    """The entries a later one did not cover, keeping order.

    Settings resolves a mapping parent and a deeper child last-one-wins, so a
    variable whose path a LATER variable covers contributed nothing to the
    resolved config. Naming it points the operator at a value that is not in
    the config being complained about, and hides the one that is. A later
    variable that goes DEEPER does not cover it: settings merges that on top
    and both are really present.

    ``non_covering`` names entries that never cover a deeper variable:
    exact-FIELD-NAME object payloads, which settings reads as the BASE value
    and deep-updates the delimiter-exploded variables on top of, so such a
    payload loses to a deeper variable in EITHER order (oracle-pinned,
    #840). Callers decide membership — the rule is about *object payloads on
    a field's own name*, not about path length: a scalar root variable
    (``…_LOG_LEVEL=INVALID``) genuinely discards a descendant settings
    ignores, and must keep covering it.
    """
    return [
        (name, path)
        for index, (name, path) in enumerate(entries)
        if not any(
            later_name not in non_covering and path[: len(later)] == later
            for later_name, later in entries[index + 1 :]
        )
    ]


def env_var_hint_for_validation_error(
    exc: Exception, environ: Mapping[str, str] | None = None
) -> str:
    """Name the ``MEMTOMEM_STM_*`` var(s) implicated in an ``STMConfig`` error.

    The rendered form of :func:`implicated_env_vars`, ``""`` when none is."""
    implicated = implicated_env_vars(exc, environ)
    if not implicated:
        return ""
    return " (env var(s) implicated: " + ", ".join(sorted(implicated)) + ")"


def implicated_env_vars(
    exc: Exception,
    environ: Mapping[str, str] | None = None,
    *,
    skip_locs: frozenset[tuple[str, ...]] = frozenset(),
) -> set[str]:
    """The ``MEMTOMEM_STM_*`` var(s) implicated in an ``STMConfig`` error.

    *skip_locs*: error locations another source supplied the value for (the
    hook's runtime flags, ``config.hook_flags_hint``); no variable is
    attributed for an error there.

    The sibling of ``_env_override_hint`` for the OTHER failure point: that one
    explains a merged-config failure inside the load path, which owns an env
    overlay to attribute against; this one explains ``STMConfig()`` itself
    failing, where the only evidence is the error location and the environment.

    Hints are derived from the var names that EXIST, never synthesized from the
    error location, so the operator is only ever pointed at something they set:

    - a var at or above the location is named (``…__CACHE__ENABLED=nope``, and
      an aggregate ``…__UPSTREAM_SERVERS`` payload whose inner entry faulted);
    - a var BELOW the location is named too, because a model-level validator
      reports at the model's own path while the offending field sits under it;
    - a ``missing`` error is the exception that needs its SIBLINGS: the field
      the error names is precisely the one nobody set, so the vars that created
      the incomplete entry are the ones to fix (``…__GH__COMMAND`` for a
      ``upstream_servers.gh.prefix`` that is missing). A var ABOVE that entry
      qualifies only if its JSON payload actually reaches it — otherwise a
      ``MEMTOMEM_STM_PROXY`` block carrying nothing but ``cache`` settings gets
      blamed for an upstream server it never mentions.

    A model-level error names every var under the model, the way
    ``_env_override_hint`` names every leaf for a root error: the validator
    that failed spans them, so narrowing would mean guessing.

    A variable a later one covered is never named — it did not contribute the
    value being complained about. See ``live_env_paths``.

    Matching is case-insensitive because settings resolves names that way; only
    names, never values, are rendered (cf. ``hide_input_in_errors``).
    """
    if not isinstance(exc, ValidationError):
        return set()
    env = os.environ if environ is None else environ
    prefix = "memtomem_stm_"
    var_paths: dict[tuple[str, ...], str] = {}
    for key in env:
        lowered = key.lower()
        if lowered.startswith(prefix) and len(lowered) > len(prefix):
            var_paths[tuple(lowered[len(prefix) :].split("__"))] = key

    def _starts_with(path: tuple[str, ...], head: tuple[str, ...]) -> bool:
        return path[: len(head)] == head

    def _payload_reaches(name: str, path: tuple[str, ...], target: tuple[str, ...]) -> bool:
        """Whether the var's JSON payload declares anything at *target*.

        Keys are matched case-insensitively as a fallback, because an error
        location reports a model field by its DECLARED name while the payload
        may spell it any way settings accepts (``'{"UPSTREAM_SERVERS": …}'``).
        Exact first, so a mapping whose keys are operator data — a server named
        ``GH`` is not the one named ``gh`` — is read literally where it can be.
        """
        try:
            node = json.loads(env[name])
        except (TypeError, ValueError, RecursionError):
            # A scalar var above the entry declared no entry. One too deep to
            # decode declared nothing settings read either; it reaches here
            # when the build never decoded it, a ``null`` block hiding it for
            # one (#1590).
            return False
        if _nested_deeper_than(node, MAX_ENV_JSON_DEPTH):
            # Past the cap settings refuses it, so it declared nothing either.
            return False
        for key in target[len(path) :]:
            if not isinstance(node, dict):
                return False
            if key in node:
                node = node[key]
                continue
            folded = [k for k in node if str(k).lower() == key.lower()]
            if not folded:
                return False
            node = node[folded[0]]
        return True

    # First position, last value — the collapse settings applies to
    # case-equivalent names — then two settings-oracle rules before the
    # covering filter (#840, both codex-reviewed against counterexamples):
    #
    # - what a variable IS is what settings RESOLVES it to, alone — never
    #   ``json.loads`` (a scalar field given ``'{}'`` resolves to the string,
    #   not a mapping) and never the schema re-derived by hand;
    # - a variable under an ancestor whose resolved value is NOT a mapping is
    #   dead in either order — settings ignores descendants of a non-mapping
    #   parent — and must not be named (this also subsumes scalar roots
    #   covering their ignored descendants);
    # - a length-1 entry whose resolved value IS a mapping is the field's own
    #   base payload, which deeper variables deep-update: it never covers.
    entries = [(name, path) for path, name in var_paths.items()]

    from memtomem_stm.config import STMConfig  # circular at module level

    resolved_alone: dict[str, Any] = {}

    def _resolved_value(name: str, path: tuple[str, ...]) -> Any:
        """What settings resolves this one variable to, at its own path."""
        if name not in resolved_alone:
            try:
                node: Any = _MappingEnvSource(STMConfig, {name.lower(): env[name]})()
            except SettingsError:
                node = _MISSING
            else:
                for part in path:
                    if not isinstance(node, dict) or part not in node:
                        node = _MISSING
                        break
                    node = node[part]
            resolved_alone[name] = node
        return resolved_alone[name]

    def _dead_under_non_mapping_parent(path: tuple[str, ...]) -> bool:
        for other, other_path in entries:
            if len(other_path) < len(path) and path[: len(other_path)] == other_path:
                value = _resolved_value(other, other_path)
                if value is not _MISSING and not isinstance(value, dict):
                    return True
        return False

    entries = [(n, p) for n, p in entries if not _dead_under_non_mapping_parent(p)]
    live = live_env_paths(
        entries,
        non_covering=frozenset(
            n for n, p in entries if len(p) == 1 and isinstance(_resolved_value(n, p), dict)
        ),
    )

    implicated: set[str] = set()
    for err in exc.errors():
        loc = tuple(str(part) for part in err.get("loc", ()))
        if not loc or loc in skip_locs:
            continue  # no path to attribute; naming every var would be noise
        for name, path in live:
            if err.get("type") == "missing":
                # Siblings of the missing field: a var that set one of them, or
                # a payload var above the entry that does declare it.
                parent = loc[:-1]
                if not parent:
                    continue
                if _starts_with(path, parent) or (
                    _starts_with(parent, path) and _payload_reaches(name, path, parent)
                ):
                    implicated.add(name)
            elif _starts_with(loc, path) or _starts_with(path, loc):
                implicated.add(name)
    return implicated


class CompressionStrategy(StrEnum):
    NONE = "none"
    AUTO = "auto"
    TRUNCATE = "truncate"
    EXTRACT_FIELDS = "extract_fields"
    SCHEMA_PRUNING = "schema_pruning"
    SKELETON = "skeleton"
    LLM_SUMMARY = "llm_summary"
    SELECTIVE = "selective"
    HYBRID = "hybrid"
    PROGRESSIVE = "progressive"


class TokenEstimationMode(StrEnum):
    """How token-equivalent response budgets are evaluated at gate time."""

    STATIC = "static"
    UNICODE = "unicode"


class TailMode(StrEnum):
    TOC = "toc"
    TRUNCATE = "truncate"


class TransportType(StrEnum):
    STDIO = "stdio"
    SSE = "sse"
    STREAMABLE_HTTP = "streamable_http"


class ExposureProfile(StrEnum):
    """Operating mode for the tool-exposure hard filter (#465).

    Controls how *signal-based* eligibility rules (runtime health,
    sensitive-metadata scan) are enforced at tool-advertisement time.
    Structural rules (composed-name overflow, duplicate names) and explicit
    config rules (``hidden``, ``expose_in_profiles``) apply in every profile
    — a profile never overrides what the operator wrote or what would break
    the client.

    - ``strict`` (default): signal rules hard-reject — flagged tools are not
      advertised, with the reason recorded in selection telemetry.
    - ``review``: signal rules demote instead of reject — flagged tools stay
      advertised but carry a ``risk_penalty`` in tool-relevance telemetry
      (#466), so an operator can observe what *would* be hidden.
    - ``explore``: signal rules are off.
    """

    STRICT = "strict"
    REVIEW = "review"
    EXPLORE = "explore"


class LLMProvider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OLLAMA = "ollama"


# Hosts whose traffic never leaves the machine — a scan-off LLM path pointed
# here does not cross a trust boundary, so the #610 startup warning stays
# silent for them.
_LOCAL_LLM_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})


class LLMCompressorConfig(BaseModel):
    provider: LLMProvider = LLMProvider.OPENAI
    model: str = "gpt-4.1-mini"
    api_key: str = ""
    base_url: str = ""
    system_prompt: str = (
        "Summarize the following content concisely, preserving all key information. "
        "Keep the summary under {max_chars} characters."
    )
    max_tokens: int = Field(default=500, gt=0)
    # Timeout for a single LLM compression call. A slow or hung LLM endpoint
    # would otherwise freeze the pipeline AFTER the upstream has already
    # responded — outside the upstream ``call_timeout_seconds`` (#206).
    # On timeout the compressor falls back to TruncateCompressor (matching
    # other LLM failure modes: privacy, circuit_breaker, llm_error).
    # Must be finite (#1560): ``gt=0.0`` alone admits ``+inf``, which is not a
    # long deadline.
    llm_timeout_seconds: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    # When true, scan the upstream response for API keys / passwords / JWT /
    # private keys before sending it to the LLM provider; on a hit, skip the
    # outbound call and fall back to TruncateCompressor (fallback_reason="privacy").
    # Default-on: an operator who flips ``compression: llm_summary`` should not
    # have to remember a second knob to avoid leaking credentials to OpenAI /
    # Anthropic / a custom ``base_url``. Set to false only when the response
    # body is known to be sensitive-free or you are using a self-hosted
    # provider you trust (e.g. local Ollama). See #289.
    privacy_scan_enabled: bool = True

    def is_external_destination(self) -> bool:
        """True when this LLM path sends text off the machine.

        OpenAI / Anthropic are always external. Ollama is treated as local only
        when its ``base_url`` host is loopback (the common self-hosted case);
        an Ollama endpoint on a remote host still crosses the boundary. Used by
        the #610 startup warning to avoid false alarms on local Ollama.
        """
        if self.provider in (LLMProvider.OPENAI, LLMProvider.ANTHROPIC):
            return True
        host = urlparse(self.base_url).hostname or ""
        return host not in _LOCAL_LLM_HOSTS

    @model_validator(mode="after")
    def _require_api_key_for_hosted_providers(self) -> LLMCompressorConfig:
        # Deliberately EAGER: every llm block in the config is validated at
        # load, even when the strategy that would use it is not selected
        # (compression: truncate with an attached llm block, or
        # extraction.enabled: false). The trade was reviewed 2026-06-11 and
        # kept: deferring the key check to first use would also defer the
        # failure of a genuinely-enabled compressor from startup to the first
        # tool call. Operators pasting an example llm block they don't use
        # yet should remove it (or use provider: ollama) — documented in
        # docs/compression.md.
        if self.provider not in (LLMProvider.OPENAI, LLMProvider.ANTHROPIC):
            return self
        if self.api_key:
            return self
        env_var = "OPENAI_API_KEY" if self.provider == LLMProvider.OPENAI else "ANTHROPIC_API_KEY"
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            self.api_key = env_val
            return self
        raise ValueError(
            f"api_key is required for provider='{self.provider.value}' "
            f"(set api_key in config or the {env_var} environment variable)"
        )


class CleaningConfig(BaseModel):
    enabled: bool = True
    strip_html: bool = True
    deduplicate: bool = True
    collapse_links: bool = True


class HybridConfig(BaseModel):
    head_chars: int = Field(default=5000, gt=0)
    tail_mode: TailMode = TailMode.TOC
    min_toc_budget: int = Field(default=200, gt=0)
    min_head_chars: int = Field(default=100, gt=0)
    head_ratio: float = Field(default=0.6, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_ordering(self) -> Self:
        # min_head_chars > head_chars makes HybridCompressor's head-budget
        # guard fire on every call, silently degrading the operator's chosen
        # hybrid strategy to plain truncation. Reject the combination at load
        # like UpstreamServerConfig does for its dependent numeric fields,
        # instead of accepting a config that is structurally a no-op.
        if self.min_head_chars > self.head_chars:
            raise ValueError(
                f"min_head_chars ({self.min_head_chars}) must be <= head_chars ({self.head_chars})"
            )
        return self


class SelectiveConfig(BaseModel):
    max_pending: int = Field(default=100, gt=0)
    pending_ttl_seconds: float = Field(default=300.0, ge=0.0, allow_inf_nan=False)
    json_depth: int = Field(default=1, gt=0)
    min_section_chars: int = Field(default=50, ge=0)
    pending_store: Literal["memory", "sqlite"] = "memory"
    pending_store_path: Path = Path("~/.memtomem/pending_selections.db")


class AutoIndexConfig(BaseModel):
    enabled: bool = False
    background: bool = False
    min_chars: int = Field(default=2000, ge=0)
    memory_dir: Path = Path("~/.memtomem/proxy_index")
    namespace: str = "proxy-{server}"


class ExtractionStrategy(StrEnum):
    """Strategy for automatic fact extraction from tool responses."""

    NONE = "none"
    LLM = "llm"
    HEURISTIC = "heuristic"
    HYBRID = "hybrid"


def _default_extraction_llm() -> LLMCompressorConfig:
    """Default LLM config for fact extraction: Ollama qwen3:4b (no-think mode)."""
    return LLMCompressorConfig(
        provider=LLMProvider.OLLAMA,
        model="qwen3:4b",
        base_url="http://localhost:11434",
        system_prompt=(
            "/no_think\n"
            "You are a knowledge extraction system. Extract discrete, atomic facts "
            "from the following tool response.\n\n"
            "Rules:\n"
            "- Each fact must be a single, self-contained statement\n"
            "- Categorize: decision, preference, technical, process, relationship, "
            "definition, reference\n"
            "- Rate confidence 0.0-1.0\n"
            "- Extract up to {max_facts} most important facts\n"
            "- Skip boilerplate, navigation, and UI text\n"
            "- Include relevant tags\n\n"
            "Respond ONLY with a JSON array:\n"
            '[{{"content": "...", "category": "...", "confidence": 0.8, '
            '"tags": ["tag1"]}}]'
        ),
        max_tokens=1000,
    )


class ExtractionConfig(BaseModel):
    """Configuration for automatic fact extraction from tool responses."""

    enabled: bool = False
    strategy: ExtractionStrategy = ExtractionStrategy.LLM
    llm: LLMCompressorConfig | None = None
    max_facts: int = Field(default=10, gt=0)
    min_response_chars: int = Field(default=500, ge=0)
    dedup_threshold: float = Field(default=0.92, ge=0.0, le=1.0)
    memory_dir: Path = Path("~/.memtomem/extracted_facts")
    namespace: str = "facts-{server}"
    background: bool = True
    max_input_chars: int = Field(default=20000, gt=0)

    def effective_llm(self) -> LLMCompressorConfig:
        """Return user-provided LLM config or the default (Ollama qwen3:4b)."""
        return self.llm or _default_extraction_llm()


class ProgressiveConfig(BaseModel):
    """Configuration for progressive (cursor-based) delivery."""

    chunk_size: int = Field(default=4000, gt=0)
    """Characters per chunk delivered to the agent."""
    max_stored: int = Field(default=200, gt=0)
    """Maximum concurrent stored progressive responses."""
    ttl_seconds: float = Field(default=1800.0, ge=0.0, allow_inf_nan=False)
    """Time-to-live for stored responses (seconds)."""
    include_structure_hint: bool = True
    """Include remaining headings/structure hint in every non-final chunk footer."""


class ToolOverrideConfig(BaseModel):
    delivery_format: Literal["legacy", "structured"] | None = None
    compression: CompressionStrategy | None = None
    max_result_chars: int | None = Field(default=None, gt=0)
    max_result_tokens: int | None = Field(default=None, gt=0, le=MAX_CHAR_BUDGET)
    """Token-equivalent budget for this tool. When set, takes precedence over
    ``max_result_chars`` and is converted to a char budget via the resolved
    ``chars_per_token`` ratio. Useful for non-Latin-script content where a
    fixed char budget under-triggers compression. See ``token_estimate.py``.

    Bounded by the char-budget ceiling so both budgets share one domain
    (#977). Python is happy to hold an arbitrarily wide int, but the resolved
    value is serialized into the response-cache fingerprint, and
    ``json.dumps`` refuses an integer past the interpreter's 4300-digit
    conversion limit -- which would fail every call to the tool, before the
    upstream is even dispatched."""
    chars_per_token: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    """Per-tool override for the chars-per-token ratio used to convert a token
    budget to a char budget. Must be finite: ``gt=0`` alone admits ``+inf``
    (#722/#977), which a config file can carry because ``json.loads`` reads
    back the bare ``Infinity`` that ``json.dumps`` writes. Falls back to the
    upstream server's ratio, then ``ProxyConfig.chars_per_token``. The budget
    it converts may be this tool's ``max_result_tokens`` or the one
    inherited from the server — the ratio
    describes what this tool returns, not where its budget is written (#929).
    Inert when the tool sets ``max_result_chars`` and no token budget of its
    own: a char budget is absolute and nothing converts into it."""
    token_estimation_mode: TokenEstimationMode | None = None
    """Per-tool gate mode. ``unicode`` measures the actual response; ``None``
    inherits the upstream or proxy setting."""
    retention_floor: float | None = Field(default=None, ge=0.0, le=1.0)
    """Override the dynamic retention floor for this tool.

    When set, the ratio guard uses this value instead of the global
    size-based scaling (<1KB→0.9, <3KB→0.75, etc.).  Useful for tools
    whose responses tolerate more aggressive compression or, conversely,
    for tools where even small losses are costly.
    """
    llm: LLMCompressorConfig | None = None
    selective: SelectiveConfig | None = None
    hybrid: HybridConfig | None = None
    progressive: ProgressiveConfig | None = None
    cleaning: CleaningConfig | None = None
    auto_index: bool | None = None
    extraction: bool | None = None
    cache: bool | None = None
    """Per-tool response-cache opt-in/out. ``None`` (default) defers to the
    server-level ``cache``, then to the global
    ``CacheConfig.tool_annotation_policy``. ``True`` force-caches this tool
    (overriding the annotation policy — e.g. to re-enable caching for a tool an
    upstream mis-annotates as a writer); ``False`` never caches it (e.g. a
    volatile read tool, or a writer on an upstream that omits annotations).
    Under the ``strict`` policy — which new configs set explicitly — ``True``
    is the supported allowlist for a known-read-only tool whose upstream omits
    annotations. The privacy / transient-key store guards still apply when
    ``True``."""
    cache_ttl_seconds: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    """Per-tool override for the response-cache TTL (seconds). ``None`` (default)
    defers to the server-level ``cache_ttl_seconds``, then to the global
    ``CacheConfig.default_ttl_seconds``. A positive value caches this tool's
    responses for that many seconds; ``0`` disables caching for this tool: while
    the resolved TTL is ``<= 0`` the lookup is bypassed, so a stale row is never
    served (mirroring the global ``default_ttl_seconds <= 0`` behavior); any
    existing on-disk row is cleaned up opportunistically (invalidated when an
    identical call next stores a text response) and otherwise expires under its
    original frozen TTL. Independent of the ``cache`` on/off
    gate: ``cache: false`` always wins (never cached); ``cache: true`` with
    ``cache_ttl_seconds: 0`` is eligible but TTL-disabled, i.e. effectively off.
    Unlike the global field, ``None`` here means *inherit*, not *never expires*."""
    hidden: bool = False
    description_override: str | None = None
    expose_in_profiles: list[ExposureProfile] | None = None
    """Exposure profiles in which this tool is advertised (#465).

    ``None`` (default) means every profile. A set list restricts the tool to
    those profiles — e.g. ``["explore"]`` keeps a destructive admin tool out
    of production exposure. Overrides the upstream-level
    ``expose_in_profiles`` when both are set. An empty list is equivalent to
    ``hidden: true``. This is a visibility constraint only; it does not
    exempt the tool from signal-based rules in the profiles where it is
    visible."""


class OriginSource(BaseModel):
    """One host-config location an imported upstream entry came from (#475)."""

    kind: str
    """Machine-readable source kind: ``claude-user`` / ``claude-project`` /
    ``mcp-json`` / ``claude-desktop`` / ``cursor-user`` / ``cursor-project``.
    Kept in lockstep with the CLI's shared source table (``cli/proxy.py``); a
    plain ``str`` rather than an enum so a config written by a newer CLI with a
    new kind still validates here. The ``cursor-*`` kinds are recorded but are
    not writable eject targets — nothing here writes a Cursor config, so an
    entry carrying one restores to an explicit ``--to`` target instead of to
    its own origin (#955)."""
    path: str | None = None
    """Filesystem anchor for path-scoped kinds: the resolved project dir for
    ``claude-project``, the ``.mcp.json`` path for ``mcp-json``, the
    ``.cursor/mcp.json`` path for ``cursor-project``."""
    pruned: bool = False
    """``True`` once this source's host entry was removed by a prune writer.
    Per-source rather than per-entry because prune permits partial failure
    across the primary source and its duplicates."""
    pruned_at: str | None = None


class UpstreamOrigin(BaseModel):
    """Import provenance for an upstream entry (#475).

    Written by the CLI import paths (``mms init`` / ``mms add --import``) so
    the entry can later be restored to its host config verbatim (``mms
    eject``). The proxy runtime never reads it — the field exists here to
    document the schema and give the CLI a validated constructor.

    ``original`` is the verbatim host entry and may contain secrets
    (``env`` / ``headers``); CLI ``--json`` outputs must strip it (see the
    redacted serializer in ``cli/proxy.py``) rather than dumping it.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: int = 1
    source: OriginSource
    duplicates: list[OriginSource] = []
    imported_at: str | None = None
    original: dict[str, Any] | None = None


class UpstreamServerConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    delivery_format: Literal["legacy", "structured"] | None = None

    command: str = ""
    args: list[str] = []
    env: dict[str, str] | None = None
    cwd: Path | None = None
    """Working directory for stdio servers. Useful for project-scoped MCP
    servers and avoids shell-specific ``cd`` wrappers on Windows."""
    prefix: str
    transport: TransportType = TransportType.STDIO
    url: str = ""
    headers: dict[str, str] | None = None
    compression: CompressionStrategy = CompressionStrategy.AUTO
    max_result_chars: int = Field(default=8000, gt=0)
    max_result_tokens: int | None = Field(default=None, gt=0, le=MAX_CHAR_BUDGET)
    """Token-equivalent budget for this upstream. When set, takes precedence
    over ``max_result_chars`` and is converted to a char budget via the
    resolved ``chars_per_token`` ratio. See ``token_estimate.py`` for the
    estimator used at gate time. Bounded for the reason given on the per-tool
    field (#977)."""
    chars_per_token: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    """Per-server override for the chars-per-token ratio. Falls back to
    ``ProxyConfig.chars_per_token`` (default 3.5, English-biased). Set to
    ~2.0 for Korean-dominant content, ~1.3 for Chinese-dominant. Must be
    finite, for the reason given on the per-tool field (#977)."""
    token_estimation_mode: TokenEstimationMode | None = None
    """Per-server token gate mode. ``None`` inherits the proxy default."""
    retention_floor: float | None = Field(default=None, ge=0.0, le=1.0)
    """Per-server retention floor override (see ToolOverrideConfig)."""
    llm: LLMCompressorConfig | None = None
    selective: SelectiveConfig | None = None
    hybrid: HybridConfig | None = None
    progressive: ProgressiveConfig | None = None
    cleaning: CleaningConfig | None = None
    tool_overrides: dict[str, ToolOverrideConfig] = {}
    auto_index: bool | None = None
    extraction: bool | None = None
    cache: bool | None = None
    """Per-server response-cache opt-in/out (see ``ToolOverrideConfig.cache``).
    ``None`` (default) defers to the global ``CacheConfig.tool_annotation_policy``;
    ``True``/``False`` force every tool on this upstream in/out of the cache —
    ``True`` is the server-wide strict-mode allowlist for a trusted read-only
    upstream that omits annotations. A per-tool ``cache`` override wins over
    this."""
    cache_ttl_seconds: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    """Per-server response-cache TTL override (see
    ``ToolOverrideConfig.cache_ttl_seconds``). ``None`` (default) defers to the
    global ``CacheConfig.default_ttl_seconds``; a positive value sets the TTL for
    every tool on this upstream; ``0`` disables caching for the whole upstream. A
    per-tool ``cache_ttl_seconds`` wins over this."""
    expose_in_profiles: list[ExposureProfile] | None = None
    """Exposure profiles in which this upstream's tools are advertised
    (#465). ``None`` (default) means every profile. Per-tool
    ``expose_in_profiles`` overrides this when set. See
    ``ToolOverrideConfig.expose_in_profiles``."""
    surfacing_enabled: bool = True
    """Opt this upstream's proxied tool responses in/out of the SURFACE stage
    (proactive memory surfacing). Default ``True`` preserves existing behavior;
    ``False`` suppresses surfacing for every tool on this server.

    Useful for third-party upstreams whose calls never match the user's LTM
    (so the per-call LTM search is pure wasted latency), or to keep a sensitive
    upstream's request context out of LTM queries entirely.

    Enforced in ``ProxyManager``, which reads this from ``stm_proxy.json`` via
    the hot-reloaded config — *not* in the ``SurfacingEngine`` relevance gate,
    which is built once at startup from the top-level ``SurfacingConfig`` and
    never sees per-upstream config. For tool-grained or glob scope instead, see
    ``SurfacingConfig.exclude_tools`` (matches ``server__tool``)."""
    max_retries: int = Field(default=3, ge=0)
    reconnect_delay_seconds: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)
    """Backoff before the first retry of a call; each later one is
    ``min(max(previous * 2, 0.1), max_reconnect_delay_seconds)``.

    Must be finite (#1602): ``inf`` only made a retry wait out
    ``overall_deadline_seconds`` without making another attempt.
    """
    max_reconnect_delay_seconds: float = Field(default=30.0, ge=0.0, allow_inf_nan=False)
    """Cap on the doubling retry backoff.

    Must be finite (#1602). The call's remaining ``overall_deadline_seconds``
    already bounds each backoff sleep, so a cap at or above that deadline (and
    at or above ``reconnect_delay_seconds``) leaves the backoff uncapped in
    effect.
    """
    connect_timeout_seconds: float = Field(default=30.0, gt=0.0, allow_inf_nan=False)
    """End-to-end budget for establishing a session with this upstream.

    One shared monotonic deadline covers transport entry (process spawn or
    HTTP/SSE connect), MCP ``initialize()``, and the ``tools/list`` discovery
    call — each phase gets whatever budget remains, so a slow phase cannot
    grant later phases a fresh window. Applied identically at first connect
    and at every reconnect.

    For network transports the same value is also passed as the SDK client
    factory's ``timeout=`` (the httpx connect budget); ``sse_read_timeout``
    stays at the SDK default so long-lived streams don't inherit the connect
    budget. Contrast with ``call_timeout_seconds`` (per tool-call attempt)
    and ``overall_deadline_seconds`` (per tool call across retries).

    Must be finite (#1560): ``gt=0.0`` alone admits ``+inf``, which is not a long deadline.
    """
    call_timeout_seconds: float = Field(default=90.0, gt=0.0, allow_inf_nan=False)
    """Per-attempt timeout for ``session.call_tool()`` against this upstream.

    Without this bound, a silently-hung upstream blocks the proxy indefinitely
    and every downstream client blocks on the proxy. On ``TimeoutError`` the
    session is force-reset (so the orphaned ``request_id`` cannot pollute a
    future call) and the retry loop proceeds to the next attempt, capped by
    ``max_retries`` and ``overall_deadline_seconds``.

    Default 90s: most tool calls complete in <30s, LLM-backed tools can take
    30-60s, 90s leaves headroom without permitting an infinite hang. Lower for
    known-fast upstreams; raise for upstreams that invoke long-running LLMs.

    Must be finite (#1560): ``gt=0.0`` alone admits ``+inf``, which is not a long deadline.
    """
    overall_deadline_seconds: float = Field(default=180.0, gt=0.0, allow_inf_nan=False)
    """Total wall-clock budget for a single tool call across all retry attempts.

    Each attempt's effective timeout is ``min(call_timeout_seconds,
    remaining_deadline)``. When the deadline is exhausted the retry loop aborts
    and ``TimeoutError`` propagates. This prevents ``call_timeout_seconds ×
    (max_retries+1)`` worst-case blowout while still allowing multiple attempts
    within a bounded window. Default 180s = 2× ``call_timeout_seconds``.

    Must be finite (#1560): ``gt=0.0`` alone admits ``+inf``, which is not a long deadline.
    """
    circuit_max_failures: int = Field(default=3, ge=0)
    """Consecutive failed calls before this upstream's circuit breaker opens.

    Counts one failure per *call* that exhausts its retry/deadline budget on a
    transport fault or timeout — not one per attempt, and not tool-level
    ``isError`` results (an erroring tool proves the upstream is alive). While
    open, calls fast-fail with a ``circuit_open`` error instead of paying the
    full retry/deadline cost; cached responses keep serving. ``0`` disables
    the breaker for this upstream. Connect-time snapshot like ``max_retries``:
    edits apply on the next restart, not via config hot-reload.
    """
    circuit_reset_seconds: float = Field(default=60.0, gt=0.0, allow_inf_nan=False)
    """Seconds an open circuit breaker waits before allowing a probe call.

    Must be finite (#1602): ``inf`` kept a tripped breaker from ever probing on
    its own and rendered as ``retry in ~infs``.
    """
    max_description_chars: int = Field(default=DEFAULT_DESCRIPTION_CHARS, ge=MIN_DESCRIPTION_CHARS)
    """Cap on the CLIENT-VISIBLE description, ``[proxied] `` prefix included.

    Composes with the global setting as ``min(server, global)``, not as an
    override. Read from the connect-time snapshot like the other per-server
    fields here, so an edit takes effect when this upstream next connects — a
    restart or a reconnect — not on a config hot-reload, and not on a
    ``tools/list_changed`` refresh, which replaces the catalogue but not the
    config it is advertised under (#893).
    """
    strip_schema_descriptions: bool = False
    origin: UpstreamOrigin | None = None
    """Import provenance (#475) — see :class:`UpstreamOrigin`. CLI-owned
    metadata: the server validates the shape but never reads it at runtime.
    Older binaries that predate the field ignore it via pydantic's default
    ``extra="ignore"``; the CLI's raw-dict load/save preserves it through
    every config mutation."""

    @model_validator(mode="after")
    def _check_ordering(self) -> Self:
        if self.reconnect_delay_seconds > self.max_reconnect_delay_seconds:
            raise ValueError(
                f"reconnect_delay_seconds ({self.reconnect_delay_seconds}) "
                f"must be <= max_reconnect_delay_seconds ({self.max_reconnect_delay_seconds})"
            )
        if self.call_timeout_seconds > self.overall_deadline_seconds:
            raise ValueError(
                f"call_timeout_seconds ({self.call_timeout_seconds}) "
                f"must be <= overall_deadline_seconds ({self.overall_deadline_seconds})"
            )
        return self


class CacheConfig(BaseModel):
    enabled: bool = True
    db_path: Path = Path("~/.memtomem/proxy_cache.db")
    default_ttl_seconds: float | None = Field(default=3600.0, ge=0.0, allow_inf_nan=False)
    max_entries: int = Field(default=10000, gt=0)
    tool_annotation_policy: Literal["conservative", "strict", "ignore"] = "conservative"
    """Which proxied tool responses are eligible for the response cache, based on
    the upstream tool's MCP annotations (``readOnlyHint`` / ``destructiveHint``).

    The proxy sits transparently in front of every upstream tool, so without a
    gate a mutating tool (``create_*`` / ``send_*`` / ``write_*`` / ``delete_*``)
    called twice with identical args within the TTL is served the first call's
    cached success WITHOUT re-executing the side effect — the agent is told it
    mutated when it did not.

    - ``conservative`` (default): cache every tool EXCEPT those that explicitly
      self-declare as writers (``readOnlyHint is False`` or
      ``destructiveHint is True``). Keeps caching for the un-annotated majority
      and for declared read-only tools, while refusing to memoize a side effect
      the upstream itself flags as mutating. A tool declaring BOTH
      ``readOnlyHint=True`` and ``destructiveHint=True`` is contradictory and
      is deliberately treated as a writer (not the spec-literal reading, which
      scopes ``destructiveHint`` to ``readOnlyHint=false`` tools) — distrusting
      a self-contradiction costs one cache slot; trusting it could replay a
      side effect. Re-enable such a tool via a per-tool ``cache: true``.
    - ``strict``: cache ONLY tools that explicitly declare ``readOnlyHint=True``.
      Safest (the MCP spec treats a missing ``readOnlyHint`` as may-mutate), but
      drops caching for every upstream that omits annotations.
    - ``ignore``: pre-gate behavior — cache every tool regardless of annotations.

    The ``conservative`` default is a compatibility choice for files that
    predate the knob: NEW config files (``mms init`` / ``mms add`` /
    ``mms add --from-clients``) are written with an explicit ``"strict"``, and
    loading a file without the key logs a migration advisory.

    A per-tool / per-server ``cache`` override (``ToolOverrideConfig.cache`` /
    ``UpstreamServerConfig.cache``) takes precedence over this policy — under
    ``strict`` that override is the allowlist for un-annotated read-only tools.
    The privacy and transient-key store guards always apply on top, regardless
    of this knob."""


class MetricsConfig(BaseModel):
    enabled: bool = True
    db_path: Path = Path("~/.memtomem/proxy_metrics.db")
    max_history: int = Field(default=10000, gt=0)


class CompressionFeedbackConfig(BaseModel):
    """Configuration for the stm_compression_feedback learning loop.

    Collection-only in this release: reports are persisted for later
    inspection via ``stm_compression_stats`` and for future auto-tuning.
    Shares the user-wide ``~/.memtomem/stm_feedback.db`` file with
    surfacing feedback (different tables; WAL mode makes concurrent
    access safe).
    """

    enabled: bool = True
    db_path: Path = Path("~/.memtomem/stm_feedback.db")
    retention_days: int = Field(default=90, ge=0)
    """#584 — days to keep ``compression_feedback`` rows before a startup
    purge deletes them. The table is otherwise append-only and unbounded.
    ``0`` disables the purge (rows kept indefinitely — the pre-#584
    behavior)."""


class ProgressiveReadsConfig(BaseModel):
    """Configuration for progressive-delivery read telemetry.

    Records one row per initial progressive response plus one row per
    ``stm_proxy_read_more`` follow-up into ``progressive_reads``.
    Aggregates surface via ``stm_progressive_stats`` and enable
    stratified analysis of follow-up rate by tool / compression
    strategy / response size. Shares the user-wide
    ``~/.memtomem/stm_feedback.db`` file with surfacing and
    compression feedback (disjoint tables; WAL mode makes concurrent
    access safe).
    """

    enabled: bool = True
    db_path: Path = Path("~/.memtomem/stm_feedback.db")
    retention_days: int = Field(default=90, ge=0)
    """#584 — days to keep ``progressive_reads`` rows before a startup purge
    deletes them. The table is append-only by design and otherwise
    unbounded. ``0`` disables the purge (rows kept indefinitely — the
    pre-#584 behavior)."""


class SelectionTelemetryConfig(BaseModel):
    """Configuration for tool-selection telemetry (#467).

    When enabled, the proxy appends one ``selection`` + one ``execution``
    JSONL record per proxied call to ``path`` (schema and redaction policy
    in ``proxy/selection_log.py``). Off by default: it is a new disk write
    path, so the operator opts in explicitly. The flag is read at startup
    (lifespan wiring, like ``metrics.enabled``) — toggling it requires a
    restart, not a hot-reload.
    """

    enabled: bool = False
    path: Path = Path("~/.memtomem/stm_selection_log.jsonl")
    sample_rate: float = Field(default=1.0, ge=0.0, le=1.0)
    """Fraction of calls recorded; applies to the selection+execution pair
    atomically so the log never contains an execution without its selection."""
    max_bytes: int = Field(default=50_000_000, gt=0)
    """Rotate the log when it reaches this size."""
    max_backups: int = Field(default=3, ge=0)
    """Rotated files kept (``.1`` … ``.N``); ``0`` truncates instead."""


class ToolRelevanceConfig(BaseModel):
    """Configuration for per-call tool-relevance ranking (#466 v0).

    Deterministic BM25 ranking of the advertised tool set against the
    call's query signal, recorded ONLY into selection telemetry
    (``candidate_features``) — exposure never changes. Inert unless
    ``selection_telemetry.enabled`` is also on (there is nowhere else for
    the ranking to go in v0), so the default-on here adds no write path
    by itself. Read per call via the hot-reloaded proxy config.
    """

    enabled: bool = True
    top_n: int = Field(default=20, gt=0)
    """Ranked candidates recorded per selection event (full advertised
    set is already in ``candidate_tools``; this bounds the scored list)."""
    ranker: Literal["bm25"] = "bm25"
    """Ranking implementation (#469), a name registered in
    ``tool_relevance.RANKERS``. Read per call like the rest of this block, so
    returning to an earlier implementation is a config edit, unless the
    environment sets ``ranker`` (the leaf variable or a JSON block variable;
    the environment overrides the file). Each implementation stamps its own
    ``ranker_version`` cohorts."""


class ExposureConfig(BaseModel):
    """Configuration for the STM-native tool-exposure hard filter (#465).

    The filter runs at advertisement time (``ProxyManager.get_proxy_tools``)
    — the proxy's tool-exposure choke point — and decides which upstream
    tools the client model gets to see. Rejected tools are not registered;
    their reject reasons land in selection telemetry (#467,
    ``reject_reasons``) when it is enabled. Relevance ranking (#466) runs
    over the filter's *output*, so a hard-rejected tool can never be
    resurrected by ranking.

    Health signals are evaluated once at proxy startup from the persisted
    metrics store (``proxy_metrics.db``), so a tool does not slide in and out
    of the advertisement as calls fail. A tool hidden for health is
    re-evaluated at the next startup: once its failures age out of
    ``health_window_hours`` it is advertised again (startup-grained half-open
    probing). What the upstream declares is re-read when it changes: a
    reconnect or a ``tools/list_changed`` re-runs the filter, reconciles what
    is registered, and — when that actually changed the registry — asks the
    clients it can reach to re-list (#917).
    """

    profile: ExposureProfile = ExposureProfile.STRICT
    health_window_hours: float = Field(default=24.0, gt=0.0)
    """Look-back window over ``proxy_metrics.db`` for per-tool health."""
    health_min_calls: int = Field(default=5, gt=0)
    """Minimum calls inside the window before health is judged at all —
    below this the tool is presumed healthy (insufficient evidence)."""
    health_error_rate_threshold: float = Field(default=0.95, gt=0.0, le=1.0)
    """Upstream-attributable error rate (transport / timeout / protocol /
    upstream_error — proxy-internal pipeline errors do not count against
    the tool) at or above which a tool is flagged unhealthy. The default
    is deliberately conservative: only consistently failing tools
    (≥95% of recent calls) are flagged."""
    review_risk_penalty: float = Field(default=0.5, ge=0.0, le=1.0)
    """Multiplicative demotion recorded for signal-flagged tools under the
    ``review`` profile: ``final_score = relevance_score * (1 - penalty)``
    in tool-relevance telemetry (#466). Exposure itself never changes in
    ``review``."""


class ToolgraphConfig(BaseModel):
    """Optional external tool-graph eligibility provider (#465).

    Consults a separate, non-proxied tool-graph MCP server for cross-server
    authorization / data-flow eligibility facts and feeds them into the
    STM-native exposure filter as an additional rule source (alongside the
    config / structural / native-signal rules already in
    ``tool_eligibility.filter_tools``). The graph is *consulted*, never
    proxied: the client never sees its tools, and STM holds **no
    Python-level dependency** on the external package — all traffic goes
    over the MCP protocol via :class:`~memtomem_stm.proxy.toolgraph_provider.ToolgraphConsultAdapter`
    (stdio transport), mirroring the surfacing LTM-consult pattern.

    Default-off: when ``enabled`` is ``True`` the stdio consult runs once at
    proxy startup, exactly like the health-flag precompute. If an upstream
    later replaces its catalogue the advertisement is rebuilt (#917) but the
    consult is not re-run, so a tool the graph never saw gets a
    ``toolgraph_unconsulted`` reason instead of defaulting to allowed —
    profile-gated like the rest of the family, so ``strict`` withholds it,
    ``review`` demotes it and ``explore`` ignores it (#918). The verdict feeds
    ``tool_eligibility.filter_tools`` via per-candidate ``toolgraph_*`` reject
    codes (profile-gated, like the native signal rules) or a whole-call
    fail-closed withhold, and pins ``graph_generation`` into selection
    telemetry. Failures map onto the four ``on_*`` knobs below. Neo4j (behind
    the graph server) is an operational prerequisite of enabling this block:
    a compatible server reports a backend outage with the typed
    ``backend_unavailable`` MCP envelope, which is classified through
    ``on_unreachable``. Untyped, unknown, or malformed error results remain
    contract failures (``on_protocol_error``).
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    source: Literal["stdio", "bundle"] = "stdio"
    """Policy source. ``stdio`` preserves the one-shot MCP consult; ``bundle``
    consumes a portable, atomically published Toolgraph policy artifact and
    never launches a Toolgraph subprocess."""
    bundle_path: Path = Path("~/.memtomem/toolgraph/policy-bundle.json")
    """Portable policy artifact used when ``source`` is ``bundle``."""
    command: str = "toolgraph"
    """Launch command for the stdio tool-graph MCP server. Defaults to the
    graph server's registered console script (mirroring the surfacing
    ``memtomem-server`` default); ``serve`` with no flag runs stdio
    (``serve --http`` is out of scope for v1 — stdio transport only)."""
    args: list[str] = ["serve"]
    env: dict[str, str] | None = None
    """Extra environment for the launched server (e.g. ``NEO4J_URI`` /
    ``NEO4J_USER`` / ``NEO4J_PASSWORD``). ``None`` inherits only mcp's safe
    default-environment allowlist (PATH / HOME / SHELL / TERM / USER /
    LOGNAME); set ``NEO4J_*`` etc. explicitly here — they are merged *over*
    that default and are not picked up from the proxy's own environment."""
    agent_id: str = "stm-proxy"
    """Identity the graph authorizes eligibility against; must be registered
    in the graph. A typo returns ``agent_found=false`` — see
    ``on_agent_not_found``."""
    server_name_map: dict[str, str] = {}
    """Maps an STM upstream connection key (the operator-chosen key in
    ``upstream_servers``) to the tool-graph server's *crawled* name. The two
    are independent strings, so they coincide only by luck; an empty map
    assumes identity and relies on a heuristic mismatch warning."""
    query_profile: str = "strict"
    """Profile passed to the upstream ``eligible_tools`` consult. Kept a free
    string (not coupled to STM's own ``ExposureProfile``) because the graph's
    profile ladder is the external package's concern; STM applies its own
    profile semantics on top."""
    on_unreachable: Literal["open", "closed"] = "open"
    """Transport down / timeout. ``open`` (default) skips the external rule
    family and advertises per STM-native rules (the graph is an enhancement,
    not a hard dependency); ``closed`` withholds every tool the graph did not
    bless (high-assurance)."""
    on_agent_not_found: Literal["fail_start", "open", "closed"] = "fail_start"
    """Graph reachable but ``agent_id`` unknown — almost always a config
    typo. ``fail_start`` (default) fails startup loudly so a typo cannot
    silently disable enforcement; ``open`` / ``closed`` are explicit opt-ins."""
    on_protocol_error: Literal["fail_start", "open", "closed"] = "fail_start"
    """Graph reachable but incompatible (missing ``eligible_tools``, malformed
    ``structuredContent``, non-int ``graph_generation``, unknown-profile
    error). ``fail_start`` (default) treats a contract break as a loud
    startup failure rather than a silent passthrough."""
    on_tool_not_found: Literal["open", "closed"] = "open"
    """A specific candidate was never crawled (the graph's blind spot).
    ``open`` (default) does not hide a working tool; ``closed`` rejects
    uncrawled candidates (high-assurance)."""
    risk_penalty_scale: float = Field(default=1.0, ge=0.0, allow_inf_nan=False)
    """Multiplier mapping the graph's per-candidate ``risk_score`` (the
    rule-based data-flow/DENY risk, ``[0,1]``) to a relevance ``risk_penalty``
    for eligible-but-risky tools (#493): ``penalty = min(risk_score * scale,
    1.0)``, demoting them in tool-relevance ranking telemetry (#466) in EVERY
    profile — never exposure (ranking can neither resurrect nor hard-reject).
    When ``> 0`` the consult runs a second, best-effort ``rank_features`` batch
    query in the same startup session; a failure there degrades to no penalties
    (logged, never a startup gate). The penalty composes with the native
    ``review_risk_penalty`` via a complement-product when both apply. ``0``
    zeroes every penalty, but it no longer skips the enrichment on its own:
    that same query also produces the per-candidate facts selection telemetry
    records (#469), so it still runs when ``selection_telemetry.enabled`` is
    set. With both off — or a disabled ``toolgraph`` block — nothing consumes
    the enrichment and it is skipped entirely."""
    timeout_seconds: float = Field(default=5.0, gt=0.0, allow_inf_nan=False)
    """Per-consult timeout for the startup batch query. Must be finite (#1560)."""
    consult_cache_enabled: bool = True
    """Disk-cache a successful consult's verdict keyed by ``graph_generation``
    (#494). On restart, a cheap generation probe is still made (so a degraded
    graph is never masked); only the expensive per-candidate ``eligible_tools`` /
    ``rank_features`` evaluation is skipped when the generation, candidate set,
    agent, profile, and backend all match a cached row."""
    consult_cache_path: Path = Path("~/.memtomem/toolgraph_consult.db")
    """SQLite path for the consult cache (#494). One DB serves all graph
    backends, disambiguated by a provider fingerprint over ``command`` / ``args``
    / env *keys*; point distinct backends sharing identical command/args/env-keys
    but different env *values* at distinct paths."""
    consult_cache_max_scopes: int = Field(default=64, gt=0)
    """Maximum number of cached consult rows kept in the #494 disk cache before
    the oldest (by ``created_at``) are trimmed on each write. Bounds growth of
    the user-wide ``toolgraph_consult.db``; one row per ``(provider, agent,
    profile, candidate-set, generation)`` scope, so this caps total rows across
    all scopes, not per scope. Must be ``>= 1`` (``0`` would trim every row on
    every write, defeating the cache)."""


# Static context window sizes (tokens) for known model families.
# Used by ProxyConfig.effective_max_result_chars() to scale compression budget.
# Prefix-matched: "claude-sonnet-4-20250514" matches "claude-sonnet-4".
# Ordered longest-prefix-first where ambiguity exists.
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    # Anthropic — Claude 4.x / 4.5 / 4.6
    "claude-opus-4": 200000,
    "claude-sonnet-4": 200000,
    "claude-haiku-4": 200000,
    # OpenAI — GPT-4.1 / o-series / GPT-4o
    "gpt-4.1-mini": 1048576,
    "gpt-4.1-nano": 1048576,
    "gpt-4.1": 1048576,
    "gpt-4o-mini": 128000,
    "gpt-4o": 128000,
    "o4-mini": 200000,
    "o3-pro": 200000,
    "o3-mini": 200000,
    "o3": 200000,
    "o1-pro": 200000,
    "o1-mini": 128000,
    "o1": 200000,
    # Google — Gemini 2.x
    "gemini-2.5-pro": 1048576,
    "gemini-2.5-flash": 1048576,
    "gemini-2.0-flash": 1048576,
    "gemini-2": 1048576,
    # Meta — Llama 4
    "llama-4-maverick": 1048576,
    "llama-4-scout": 512000,
    "llama-4": 512000,
    # Open-weight
    "qwen-3": 131072,
    "qwen3": 131072,
    "deepseek-r1": 131072,
    "deepseek-v3": 131072,
    "mistral-large": 131072,
    "codestral": 262144,
    "command-a": 262144,
}


_EMBEDDING_PROVIDER_DEFAULTS: dict[str, str] = {
    "ollama": "http://localhost:11434",
    "openai": "https://api.openai.com",
}


class RelevanceScorerConfig(BaseModel):
    """Configuration for query-aware relevance scoring.

    When ``embedding_provider`` is ``"openai"``, the ``OPENAI_API_KEY``
    environment variable must be set for authentication.
    """

    scorer: str = "bm25"
    """Scorer type: "bm25" (default, zero-latency) or "embedding" (semantic)."""
    embedding_provider: str = "ollama"
    """Embedding provider: "ollama" or "openai". Only used when scorer="embedding"."""
    embedding_model: str = "nomic-embed-text"
    """Embedding model name. Only used when scorer="embedding"."""
    embedding_base_url: str | None = None
    """Embedding API base URL. Defaults to the provider's standard endpoint
    (Ollama → http://localhost:11434, OpenAI → https://api.openai.com).
    Only used when scorer="embedding"."""
    embedding_timeout: float = Field(default=10.0, gt=0.0, allow_inf_nan=False)
    """Embedding API HTTP timeout in seconds. Must be finite (#1560)."""
    embedding_cache_size: int = Field(default=256, ge=0)
    """How many embeddings one scorer instance holds, keyed on provider, model
    and text. Section bodies repeat across calls while the query rotates, so a
    pass that would have re-sent them now sends only what is new — and a pass
    with nothing new sends no request at all, saving a round trip that costs up
    to ``embedding_timeout`` on a cold backend. ``0`` disables the cache.
    Budget roughly 25 KB per entry for a 768-dimension model (a Python list of
    boxed floats). Held per scorer instance, so it is dropped when a
    ``relevance_scorer`` edit rebuilds the scorer — with the exception the
    SELECTIVE path documents and HYBRID shares: both run the compressor that
    caches the scorer it was built with, and that compressor is keyed on
    ``selective``, so a scorer-only edit reaches them at the next selective
    rebuild. Only used when scorer="embedding"."""
    privacy_scan_enabled: bool = True
    """Screen what the embedding scorer would send — the context query, each
    section's title and first 500 body characters, and the response they came
    from — for API keys, passwords, provider tokens, JWTs and private keys. On
    a match the pass is scored with BM25 and nothing is sent (#1382), the same
    rule ``LLMCompressorConfig.privacy_scan_enabled`` applies to LLM
    summaries. Set to false only for an endpoint you trust with that text;
    for a non-loopback ``embedding_base_url`` the proxy then logs a WARNING
    when it builds its shared scorer — at startup and on a config edit that
    rebuilds it. Only used when scorer="embedding"."""

    def is_external_destination(self) -> bool:
        """True when ``embedding_base_url`` is not a loopback host.

        Judged by host alone, unlike ``LLMCompressorConfig``: an
        OpenAI-compatible embedding server on localhost keeps the text on the
        machine whatever ``embedding_provider`` says. A URL that does not parse
        counts as external: the answer only decides whether to warn, and the
        manager asks it while building the scorer, where raising would turn a
        bad URL — today a BM25 fallback per call — into a startup failure.
        """
        try:
            host = urlparse(self.embedding_base_url or "").hostname or ""
        except ValueError:
            return True
        return host not in _LOCAL_LLM_HOSTS

    @model_validator(mode="after")
    def _apply_provider_default_url(self) -> "RelevanceScorerConfig":
        if self.embedding_base_url is None:
            self.embedding_base_url = _EMBEDDING_PROVIDER_DEFAULTS.get(
                self.embedding_provider, "http://localhost:11434"
            )
        return self


def _model_arms(annotation: Any) -> list[type[BaseModel]] | None:
    """BaseModel arms of *annotation* after unwrapping ``Annotated``/unions.

    Returns ``None`` when descending would risk false positives: a non-model
    leaf, a mixed union (model | free-form), or anything else where key
    existence isn't defined by a model schema. The classification is read off
    the annotation itself — no name allowlist — so it stays correct as the
    config models evolve.
    """
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        arms: list[type[BaseModel]] = []
        for arm in get_args(annotation):
            if arm is type(None):
                continue
            sub = _model_arms(arm)
            if sub is None:  # mixed union — don't guess, don't descend
                return None
            arms.extend(sub)
        return arms or None
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    return None


def _container_value_arms(annotation: Any) -> tuple[str, list[type[BaseModel]]] | None:
    """Classify a container annotation whose *values* are models.

    Returns ``("dict", arms)`` for ``dict[str, Model]`` (user-defined keys —
    descend into values only) or ``("list", arms)`` for ``list[Model]``;
    ``None`` for free-form containers (``dict[str, str]``, ``dict[str, Any]``)
    and everything else.
    """
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    origin = get_origin(annotation)
    if origin is dict:
        args = get_args(annotation)
        if len(args) == 2 and (arms := _model_arms(args[1])) is not None:
            return ("dict", arms)
    elif origin in (list, tuple, set):
        args = get_args(annotation)
        if args and (arms := _model_arms(args[0])) is not None:
            return ("list", arms)
    return None


def _unknown_keys_via_arms(
    arms: list[type[BaseModel]], data: Mapping[str, Any], prefix: str
) -> list[str]:
    """Unknown keys under a (possibly multi-arm) model annotation.

    With several model arms (none in today's tree), only keys unknown to
    *every* arm are flagged — conservative, no false positives.
    """
    per_arm = [find_unknown_keys(arm, data, prefix) for arm in arms]
    common = set(per_arm[0])
    for other in per_arm[1:]:
        common &= set(other)
    return sorted(common)


def find_unknown_keys(
    model_cls: type[BaseModel], data: Mapping[str, Any], prefix: str = ""
) -> list[str]:
    """Dotted paths in *data* that no field of *model_cls* (recursively) accepts.

    The proxy config models deliberately keep pydantic's default
    ``extra="ignore"`` for forward compatibility (older binaries must ignore
    fields written by newer CLIs — see ``UpstreamServerConfig.origin``), which
    means a typo'd key is silently dropped at load time. This walker gives the
    load path and ``mms config validate`` a way to *name* those dropped keys
    without giving up the lenient validation.

    Key-existence only: a value of the wrong runtime type (a string where a
    model object belongs) is skipped silently — ``model_validate`` owns type
    errors. ``dict[str, Model]`` fields (``upstream_servers``,
    ``tool_overrides``) have user-defined keys, so only their values are
    descended; free-form leaves (``env``, ``headers``, ``origin.original``,
    ``server_name_map``) are never descended.
    """
    unknown: list[str] = []
    known: dict[str, Any] = {}
    for name, field in model_cls.model_fields.items():
        known[name] = field.annotation
        if field.alias:
            known[field.alias] = field.annotation
    for key, value in data.items():
        path = f"{prefix}{key}"
        if key not in known:
            unknown.append(path)
            continue
        annotation = known[key]
        if (arms := _model_arms(annotation)) is not None:
            if isinstance(value, Mapping):
                unknown.extend(_unknown_keys_via_arms(arms, value, f"{path}."))
        elif (container := _container_value_arms(annotation)) is not None:
            kind, arms = container
            if kind == "dict" and isinstance(value, Mapping):
                for sub_key, sub_value in value.items():
                    if isinstance(sub_value, Mapping):
                        unknown.extend(
                            _unknown_keys_via_arms(arms, sub_value, f"{path}.{sub_key}.")
                        )
            elif kind == "list" and isinstance(value, list):
                for i, item in enumerate(value):
                    if isinstance(item, Mapping):
                        unknown.extend(_unknown_keys_via_arms(arms, item, f"{path}[{i}]."))
    return sorted(unknown)


@dataclass(frozen=True)
class ConfigLoadResult:
    """Outcome of ``ProxyConfig.load_from_file_with_status``.

    ``error`` is set iff the path could not be examined, or the file could
    not be read, parsed or validated — the case a running server silently
    papers over by falling back to env/default config. A missing file
    ("no such entry" from the OS) is not an error (``config`` may still carry
    the env-only/defaults rebuild under ``missing_ok=True``).
    """

    config: ProxyConfig | None
    error: str | None
    unknown_keys: tuple[str, ...] = ()
    error_kind: Literal["unreadable", "invalid"] | None = None
    """Which failure ``error`` describes, for callers that answer differently:
    ``unreadable`` when the path could not be expanded or examined, or the
    file could not be read (an ``OSError``; a ``RuntimeError`` or
    ``ValueError`` from the path itself, #1638),
    ``invalid`` when it was read but could not be decoded, parsed or
    validated. ``None`` whenever ``error`` is ``None``. The same split
    ``mms``'s own config readers use for their ``config_unreadable`` /
    ``config_invalid`` failure codes (#1138)."""
    env_error: str | None = None
    """Set when the ``MEMTOMEM_STM_PROXY`` environment is not the one
    ``config`` reflects. Two shapes, and the second is independent of whether a
    file exists:

    * there is no config FILE and the env-only overlay failed to validate, so
      ``config`` is a defaults rebuild matching neither the environment nor
      any file;
    * the overlay dropped a bare payload entirely — malformed JSON, or a
      decoded non-object (see ``EnvOverlayResult.rejected``) — which resolves
      to an empty fragment indistinguishable from an unset environment. That
      one is reported with a file present too: the file then decides a config
      the operator's environment was meant to override.

    Separate from ``error`` because the two call for different handling: a
    running server tolerates this and starts on defaults (the historical
    behavior ``error`` drives), while a command that WRITES somewhere the
    config names must not act on a path the operator did not choose.
    """
    file_state: ConfigFileState | None = None
    """The state of the file ``config`` was read from, taken from the open
    descriptor before the read (#1692). Set only when ``config`` came from that
    read; ``None`` for every result that read no file into ``config``. A path
    stat taken around the load cannot say which file the read opened: the path
    may name another file during the read and the same one again afterwards.
    ``ProxyConfigLoader`` compares this with its path stats and does not mark a
    config as loaded when they disagree."""


class ProxyConfig(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    enabled: bool = False
    config_path: Path = Path("~/.memtomem/stm_proxy.json")
    upstream_servers: dict[str, UpstreamServerConfig] = {}
    delivery_format: Literal["legacy", "structured"] = "legacy"
    default_compression: CompressionStrategy = CompressionStrategy.AUTO
    default_max_result_chars: int = Field(default=16000, gt=0)
    max_upstream_chars: int = Field(default=10_000_000, gt=0)
    """Hard cap on the size of the upstream response loaded into memory before
    compression. A misbehaving (or malicious) upstream returning a 100 MB
    payload would otherwise OOM the proxy. When the cap is exceeded the
    response is truncated with a notice and the call is recorded as
    ``upstream_error`` / ``oversize`` in ``proxy_metrics.db``.

    Default 10 M chars (~10 MB UTF-8). Per-server / per-tool overrides are a
    follow-up if needed.
    """
    max_upstream_bytes: int = Field(default=41_943_040, gt=0)
    """UTF-8 JSON byte cap on each inbound MCP message envelope (40 MiB).

    Unlike ``max_upstream_chars``, this includes non-text content,
    ``structuredContent``, ``_meta`` and error envelopes. Oversized messages
    are rejected instead of truncated because arbitrary structured or binary
    payloads cannot be truncated without corrupting their schema.

    The cap is enforced on each decoded message's compact JSON size, measured
    where the transport hands the message to the client session. Insignificant
    whitespace an upstream may have sent is therefore not counted, and neither
    are defaults that validation fills in further along: a validated result
    model can serialize larger than the envelope that carried it — a content
    block's omitted ``type`` discriminator is added per block — so a result
    measured after parsing is a different number and is not what this bounds.
    """
    min_result_retention: float = Field(default=0.65, ge=0.0, le=1.0)
    relevance_scorer: RelevanceScorerConfig = Field(default_factory=RelevanceScorerConfig)
    """Minimum fraction of response to preserve after compression (0-1).

    If ``default_max_result_chars`` or per-tool ``max_result_chars`` would
    retain less than this fraction of the cleaned response, the effective
    budget is raised to ``len(response) * min_result_retention``.

    Default 0.65 ensures at least 65% of every response survives compression.
    Set to 0 to disable and use fixed budgets only.
    """
    max_description_chars: int = Field(default=DEFAULT_DESCRIPTION_CHARS, ge=MIN_DESCRIPTION_CHARS)
    """Cap on the CLIENT-VISIBLE description, ``[proxied] `` prefix included.

    The effective budget for an upstream is ``min(server, global)``, so raising
    only this one does not widen a stricter per-server value. Read live, but
    applied only where a tool is advertised, so a description already
    registered keeps the length it was given until the next registration — a
    restart, or an upstream catalogue change (#893).
    """
    host_description_cap: int | None = Field(default=None, ge=MIN_DESCRIPTION_CHARS)
    """Explicit host description limit, including the proxy prefix and hints.

    Unset means unknown: no host limit is inferred. Applied at the next
    advertisement alongside min(server, global); restart to apply reliably.
    """
    strip_schema_descriptions: bool = False
    advertise_context_query: bool = False
    """Advertise the proxy-only ``_context_query`` string in every upstream
    tool schema. Opt-in preserves existing catalogs; the argument is stripped
    before forwarding and only guides query-aware compression and surfacing."""
    recover_upstream_description: bool = False
    """Also return the text a ``description_override`` replaced (#1014).

    Off by default, and the default is the safe direction rather than the
    convenient one. An override exists to decide what the MODEL is told; one
    legitimate use is neutralizing an upstream description that is misleading
    or actively hostile. Handing that same text back through recovery would
    undo the override for the one reader it was written for, and no scan here
    can help: the credential patterns look for secrets, not for instructions.

    Turn it on when the operator wants recovery to double as a diagnostic and
    accepts that upstream text reaches the model. Shaped like
    ``advertise_context_query`` above: global-only, read at the next
    advertisement, restart to apply reliably."""
    # Bounded lock acquisition timeout (#208). Applies to internal state
    # locks in ``ProxyManager`` (selective compressor, LLM compressor,
    # extractor). A timeout here raises ``LockTimeoutError`` → recorded as
    # ``ErrorCategory.LOCK_TIMEOUT`` — distinct from upstream TIMEOUT (#206)
    # since lock hangs indicate an internal bug (deadlock / stuck holder),
    # not a slow dependency. Default 30s: anything longer is almost
    # certainly a bug in the lock-holding code. Must be finite (#1560).
    lock_timeout_seconds: float = Field(default=30.0, gt=0.0, allow_inf_nan=False)
    consumer_model: str = ""
    context_budget_ratio: float = Field(default=0.05, ge=0.0, le=1.0)
    chars_per_token: float = Field(default=3.5, gt=0.0, allow_inf_nan=False)
    """Default chars-per-token ratio used to convert token budgets into char
    budgets. Must be finite (#977): a non-finite ratio here reaches every
    conversion that has not been given a server or tool ratio of its own,
    the model-aware budget below included. The
    default ``3.5`` is English-biased (ASCII text averages ~4.0 chars/token
    for cl100k_base). Set to ~2.0 for Korean-dominant
    workloads, ~1.3 for Chinese-dominant. Per-server / per-tool overrides
    are available on ``UpstreamServerConfig`` and ``ToolOverrideConfig``.
    Also used inside ``effective_max_result_chars()`` to convert the
    consumer model's context window from tokens to chars."""
    token_estimation_mode: TokenEstimationMode = TokenEstimationMode.STATIC
    """``static`` preserves chars-per-token conversion. ``unicode`` uses the
    runtime codepoint estimator and remains opt-in in 0.1.x."""
    cache: CacheConfig = Field(default_factory=CacheConfig)
    auto_index: AutoIndexConfig = Field(default_factory=AutoIndexConfig)
    extraction: ExtractionConfig = Field(default_factory=ExtractionConfig)
    metrics: MetricsConfig = Field(default_factory=MetricsConfig)
    compression_feedback: CompressionFeedbackConfig = Field(
        default_factory=CompressionFeedbackConfig
    )
    progressive_reads: ProgressiveReadsConfig = Field(default_factory=ProgressiveReadsConfig)
    selection_telemetry: SelectionTelemetryConfig = Field(default_factory=SelectionTelemetryConfig)
    tool_relevance: ToolRelevanceConfig = Field(default_factory=ToolRelevanceConfig)
    exposure: ExposureConfig = Field(default_factory=ExposureConfig)
    toolgraph: ToolgraphConfig = Field(default_factory=ToolgraphConfig)

    @model_validator(mode="after")
    def _check_nonempty_upstream_prefixes(self) -> Self:
        # Empty / whitespace-only prefix produces composed names like
        # ``__list_items`` and skews ``tool_name_budget.composed_length``
        # (the prefix portion is zero), so the 64-char overflow guard
        # underestimates the real surface name a client sees. A single
        # empty prefix also slips past the uniqueness check below. Fail
        # at config load and name the upstream key so the user sees
        # which entry has the typo.
        empty = prefixes.empty_prefix_keys(
            {server_key: cfg.prefix for server_key, cfg in self.upstream_servers.items()}
        )
        if empty:
            raise ValueError(f"Empty upstream prefix in upstreams: {empty}")
        return self

    @model_validator(mode="after")
    def _check_unique_upstream_prefixes(self) -> Self:
        # Two upstreams sharing a prefix make composed names <prefix>__<tool>
        # collide. ProxyManager keeps a shared `seen_prefixed` set as
        # defense-in-depth and silently drops the second-loaded duplicate
        # with a logger.warning, so the user sees mysterious missing tools
        # instead of a config error. Surface the collision at load time.
        # The detection + wording live in ``proxy/prefixes.py``, shared with
        # the CLI's pre-save check so both sides can't diverge.
        collisions = prefixes.prefix_collisions(
            {server_key: cfg.prefix for server_key, cfg in self.upstream_servers.items()}
        )
        if collisions:
            raise ValueError(prefixes.format_collision_error(collisions))
        return self

    def effective_max_result_chars(self) -> int:
        """Compute max_result_chars scaled by consumer model's context window.

        If ``consumer_model`` is set and matches a known model prefix,
        the budget is ``context_window * context_budget_ratio * chars_per_token``
        (tokens → chars), capped at ``default_max_result_chars``. The
        ``chars_per_token`` field defaults to ``3.5`` (English-biased) and
        is configurable for non-Latin-script workloads.
        """
        if not self.consumer_model:
            return self.default_max_result_chars
        # Prefix match: "claude-sonnet-4-20250514" matches "claude-sonnet-4"
        ctx_tokens = None
        for prefix, tokens in MODEL_CONTEXT_WINDOWS.items():
            if self.consumer_model.startswith(prefix):
                ctx_tokens = tokens
                break
        if ctx_tokens is None:
            return self.default_max_result_chars
        # Through the shared helper so the whole chain has exactly one
        # multiplication site (#977): this branch used to do its own, and a
        # guard placed only in the helper would have left the budget every
        # default-budget call runs under still able to raise. The scaled token
        # count is computed here and passed as ``tokens`` so the operands
        # associate exactly as they did before -- grouping them the other way
        # (``ratio * chars_per_token`` first) shifts the last bit and moves
        # some in-range budgets by one character.
        model_budget = tokens_to_chars(ctx_tokens * self.context_budget_ratio, self.chars_per_token)
        if model_budget <= 0:
            # context_budget_ratio is validated ge=0.0, so 0 is a legal value —
            # but a 0-char budget would flow into every per-server max_chars
            # and compress responses to nothing whenever min_result_retention
            # (itself disable-able with 0) doesn't rescue it. A degenerate
            # model budget means "model scaling effectively off", not "no
            # output": fall back to the static default, which is gt=0.
            return self.default_max_result_chars
        return min(model_budget, self.default_max_result_chars)

    @staticmethod
    def load_from_file(
        path: Path,
        env_overrides: EnvOverlayResult | dict[str, Any] | None = None,
        *,
        missing_ok: bool = True,
        log_warnings: bool = True,
    ) -> ProxyConfig | None:
        """Load config from *path*. Returns ``None`` when the path cannot be
        expanded or examined, or the file cannot be read, parsed or validated
        (with ``missing_ok=True``, distinct from file-not-found which returns
        a default ``ProxyConfig``).

        When *env_overrides* is supplied it is deep-merged on top of the file
        contents so env-set fields win over file-set fields, matching the
        ``env > file > defaults`` precedence documented in
        ``docs/configuration.md``.

        With ``missing_ok=False`` a missing file returns ``None`` instead of
        the env-only/defaults rebuild. Callers that already hold a better
        env-aware config than a rebuild from the overlay — ``STMConfig()``'s
        pydantic-settings parse, which is the authoritative reading of the
        environment — use this to decline the swap in a single atomic call,
        rather than a separate ``exists()``
        pre-check that races with file deletion. A file deleted between the
        existence check and the read also lands on ``None`` here, so every
        disappearance mode converges on "do not swap".

        Callers that need to distinguish "missing" from "unreadable" or
        "present but invalid" use ``load_from_file_with_status`` instead.
        """
        return ProxyConfig.load_from_file_with_status(
            path, env_overrides, missing_ok=missing_ok, log_warnings=log_warnings
        ).config

    @staticmethod
    def load_from_file_with_status(
        path: Path,
        env_overrides: EnvOverlayResult | dict[str, Any] | None = None,
        *,
        missing_ok: bool = True,
        log_warnings: bool = True,
        log_errors: bool = True,
    ) -> ConfigLoadResult:
        """``load_from_file`` with the failure mode preserved in the result.

        Same loading semantics and logging; additionally reports (a) an
        ``error`` string when the path cannot be expanded or examined, or the
        file cannot be read, parsed or validated — so the server can surface
        "running defaults because the file is broken" in health output
        instead of only a stderr line — and (b) the ``unknown_keys`` the
        lenient validation silently dropped, walked over the raw file dict
        *before* the env merge so an env-injected key can
        never be misattributed as a file typo.

        ``error`` and the failure log lines come from ``config_load_error_summary``
        (location + type for a validation error, position for a JSON error,
        type name otherwise; never ``input_value``): ``error`` flows to the
        MCP client via ``stm_proxy_health``, and a mistyped secret-bearing
        field would otherwise embed the secret itself.

        ``log_warnings=False`` suppresses the advisory warnings (permissive
        mode, unknown keys, missing ``cache.tool_annotation_policy``) for
        re-loads of a file some earlier load already warned about — e.g. ``ProxyManager.start()``'s empty-upstreams
        fallback, which would otherwise duplicate them at startup. Parse
        failures are logged by default: a silent ``None`` is the dark-failure
        mode this module exists to prevent. Read-only diagnostics that surface
        the returned ``error`` themselves pass ``log_errors=False`` so the same
        failure is not reported twice.

        The OS answers for the path as written before anything normalizes it
        (#1638): ``resolve()`` is lexical about ``..`` and would replace
        ``loop/../proxy.json`` with a readable sibling the OS refuses to reach,
        and on 3.12 it raises on a symlink loop. So the spelling is stat()ed and
        read as given, and resolved only to name it in log lines. A path that
        cannot be expanded or examined (anything but "no such entry") is
        ``unreadable``, the same as one that cannot be read.
        """
        expanded, resolved, present, examine_error = _examine_config_spelling(path)
        # Every log line below names the file through ``shown``: a path can carry a
        # newline or a bidi control, which would forge or reorder the line (#1166).
        shown = _disp(str(resolved))
        if examine_error is not None:
            if log_errors:
                logger.warning(
                    "Failed to parse proxy config %s: %s",
                    shown,
                    _disp(config_load_error_summary(examine_error)),
                )
            return ConfigLoadResult(
                config=None,
                error=config_load_error_summary(examine_error),
                error_kind="unreadable",
            )
        overlay = _as_overlay(env_overrides)
        env_data = overlay.fragment if overlay is not None else None
        # Independent of whether the surviving fragment is empty: a dropped
        # bare block leaves nothing behind to validate, which is exactly why
        # the fragment cannot be the thing that decides this.
        env_rejected = _rejected_env_error(overlay)
        if not present:
            logger.debug("Proxy config file not found: %s", shown)
            if not missing_ok:
                return ConfigLoadResult(config=None, error=None)
            if env_data:
                try:
                    env_config = ProxyConfig.model_validate(env_data)
                    if log_warnings:
                        # An env-only setup is a supported shape and needs the
                        # same inert-upstream advisory as a file. This branch
                        # is the `missing_ok=True` callers (CLI, loader); the
                        # server takes `missing_ok=False` and warns from
                        # `_apply_proxy_file_config` instead.
                        warn_if_upstreams_inert(
                            _upstream_inert_state(env_data, enabled=env_config.enabled),
                            len(env_config.upstream_servers),
                            resolved,
                            logger_=logger,
                        )
                    return ConfigLoadResult(config=env_config, error=None, env_error=env_rejected)
                except Exception as exc:
                    if log_errors:
                        logger.warning(
                            "Env-only proxy config failed validation: %s%s — using defaults",
                            _disp(config_load_error_summary(exc)),
                            _env_override_hint(exc, overlay),
                        )
                    # Reported, not raised: the defaults rebuild stays the
                    # result so every existing caller behaves as before, while
                    # a caller that cannot safely accept "some other config"
                    # can see that this one is not the operator's.
                    return ConfigLoadResult(
                        config=ProxyConfig(), error=None, env_error=config_load_error_summary(exc)
                    )
            return ConfigLoadResult(config=ProxyConfig(), error=None, env_error=env_rejected)
        # Warn if config is group/world-readable (may contain API keys)
        mode = _permissive_mode(expanded)
        if mode is not None and log_warnings:
            logger.warning(
                "Proxy config %s has permissive mode %o — consider restricting to 0600",
                shown,
                mode,
            )
        file_data: dict[str, Any] | None = None
        unknown_keys: tuple[str, ...] = ()
        try:
            # A regular file only: a FIFO with no writer (say, a config symlink
            # retargeted at one while the server runs) would block the read.
            raw, read_stat = read_regular_file_with_stat(expanded)
            loaded = json.loads(raw.decode("utf-8"))
            if not isinstance(loaded, dict):
                # Reject non-object roots BEFORE the env merge: ``[]`` would
                # otherwise slip through ``_deep_merge`` (``dict([])`` is
                # ``{}``) and an env override on top would validate cleanly,
                # silently accepting an invalid config file.
                raise _ConfigRootTypeError(loaded)
            file_data = loaded
            unknown_keys = tuple(find_unknown_keys(ProxyConfig, file_data))
            data = _deep_merge(file_data, env_data) if env_data else file_data
            config = ProxyConfig.model_validate(data)
            if unknown_keys and log_warnings:
                # One aggregated line, not one per key: the hot-reload loader
                # re-runs this on every mtime change.
                logger.warning(
                    "Proxy config %s has %d unknown key(s) (ignored — possible typo): %s",
                    shown,
                    len(unknown_keys),
                    ", ".join(_disp(key) for key in unknown_keys),
                )
            if log_warnings and config.cache.enabled and not _has_annotation_policy(data):
                # Migration advisory: new configs written by `mms init`/`mms add`
                # carry an explicit "strict", but a key-less legacy file keeps
                # the conservative Pydantic default. Checked against the MERGED
                # data (not the raw file) so an env-supplied policy — an
                # explicit operator choice — suppresses it. Skipped with the
                # cache disabled: the only other policy reader, the timeout-
                # retry gate, treats strict and conservative identically.
                logger.warning(
                    "Proxy config %s does not set cache.tool_annotation_policy — using the "
                    "'conservative' default. New configs are created with 'strict'; add "
                    '"cache": {"tool_annotation_policy": "strict"} (or "conservative" to '
                    "pin current behavior) to silence this.",
                    shown,
                )
            if log_warnings:
                # Checked against the MERGED data so an env-enabled proxy
                # stays quiet.
                warn_if_upstreams_inert(
                    _upstream_inert_state(data, enabled=config.enabled),
                    len(config.upstream_servers),
                    resolved,
                    logger_=logger,
                )
            return ConfigLoadResult(
                config=config,
                error=None,
                unknown_keys=unknown_keys,
                env_error=env_rejected,
                file_state=_config_file_state(read_stat),
            )
        except (json.JSONDecodeError, Exception) as exc:
            # The parse-failure warning dominates; the unknown-keys warning is
            # suppressed here but the paths stay in the result for `mms
            # config validate` to report alongside the errors.
            if log_errors:
                logger.warning(
                    "Failed to parse proxy config %s: %s%s",
                    shown,
                    _disp(config_load_error_summary(exc)),
                    _env_override_hint(exc, overlay, file_data),
                )
            return ConfigLoadResult(
                config=None,
                error=config_load_error_summary(exc),
                unknown_keys=unknown_keys,
                error_kind="unreadable" if isinstance(exc, OSError) else "invalid",
            )


def effective_compression(cfg: UpstreamServerConfig, proxy_cfg: ProxyConfig) -> CompressionStrategy:
    """Resolve an upstream's compression strategy against the global default.

    #292: ``ProxyConfig.default_compression`` was previously unread, so an
    operator setting it in ``stm_proxy.json`` saw no effect on any upstream —
    every server fell back to its own default of AUTO. ``model_fields_set``
    distinguishes "operator omitted compression" (→ honour the global default)
    from "operator explicitly typed ``compression: auto``" (→ honour their
    explicit choice).

    Lives here, beside the models it reads, so every reader shares it (#926):
    the proxy manager, the tuner and the CLI each held their own copy, and
    #924 was two of those copies disagreeing.
    """
    if compression_source(cfg) == "server":
        return cfg.compression
    return proxy_cfg.default_compression


def compression_source(cfg: UpstreamServerConfig) -> Literal["server", "global"]:
    """Which level decides a server's strategy: its own field or the global default.

    The predicate ``effective_compression`` resolves with, exposed for readers
    that report where a strategy came from (``mms list --json``, #1043) so they
    cannot drift from the resolver. ``server`` means the field was supplied at
    the server level, by the file or by an environment variable addressing that
    server; ``global`` means it was omitted and ``default_compression`` applies.
    """
    return "server" if "compression" in cfg.model_fields_set else "global"


def effective_compression_pair(
    cfg: UpstreamServerConfig,
    override: ToolOverrideConfig | None,
    proxy_cfg: ProxyConfig,
) -> tuple[CompressionStrategy, HybridConfig | None]:
    """Full per-tool precedence: tool override → per-server → global default.

    Both fields resolve together because the convention suffix reads them
    together: ``hybrid`` decides whether the HYBRID strategy needs a retrieval
    hint at all. Every reader that needs a tool's effective strategy calls this
    (#926) — a partial copy is how the advertisement and the call path drifted
    apart in #924, and how the tuner came to recommend pinning a strategy the
    global default had already selected.

    Callers must not pair a server config from one reload generation with a
    global from another: resolving a connect-time omission against a newer
    global can name a follow-up tool the call will not use. Deliberately
    passing a retired connect-time config for a server the file no longer
    defines is fine, as long as every reader resolves that same object against
    the same global.
    """
    compression = effective_compression(cfg, proxy_cfg)
    hybrid = cfg.hybrid
    if override is not None:
        if override.compression is not None:
            compression = override.compression
        if override.hybrid is not None:
            hybrid = override.hybrid
    return compression, hybrid


def effective_delivery_format(
    server: UpstreamServerConfig, override: ToolOverrideConfig | None, config: ProxyConfig
) -> Literal["legacy", "structured"]:
    if override is not None and override.delivery_format is not None:
        return override.delivery_format
    return server.delivery_format or config.delivery_format


def effective_token_estimation_mode(
    server: UpstreamServerConfig, override: ToolOverrideConfig | None, config: ProxyConfig
) -> TokenEstimationMode:
    if override is not None and override.token_estimation_mode is not None:
        return override.token_estimation_mode
    return server.token_estimation_mode or config.token_estimation_mode


def effective_max_result_chars(
    cfg: UpstreamServerConfig,
    override: ToolOverrideConfig | None,
    proxy_cfg: ProxyConfig,
) -> tuple[int, int | None]:
    """The char budget a call runs under, and the token budget behind it.

    Mirrors the strategy precedence above, for the other field a reader is
    likely to want: a token budget takes precedence over a char budget at the
    same level, and a server that omits ``max_result_chars``
    defers to the model-aware global (``effective_max_result_chars()``) rather
    than to that literal default. The second element is the token budget when
    one is in force, so a caller can tell "1000 chars because 400 tokens" from
    "1000 chars" — the two differ for a caller reasoning about what an edit to
    a char field would do, and at which level it would have to be written.

    Shared for the same reason as the strategy pair (#926): the tuner reading
    the nominal ``max_result_chars`` saw 8000 where a call ran under a global
    16000, and recommended an "increase" that was a cut.

    ``chars_per_token`` resolves on its own axis — tool override → server →
    proxy default — independently of the level the token budget comes from
    (#929). The ratio describes the *content a tool returns* (a tool serving
    CJK text needs a different one than its English neighbour), so a tool that
    states its ratio and inherits the server's token budget gets both. Reading
    the tool ratio only beside a tool token budget silently dropped it, against
    what the field docstrings and the configuration guide both promise. A
    per-tool ``max_result_chars`` with no per-tool token budget beside it still
    ends the question before any ratio applies: a char budget is absolute, and
    nothing converts into it. Set both on one tool and tokens win, as they do
    at every other level, so the ratio stays live.

    What this returns is the *nominal* budget, resolved on every call whatever
    the mode. ``token_estimation_mode`` set to ``unicode`` measures the
    response and derives its own char budget from that, and ``progressive`` has
    no result-size gate at all, so neither lets this value decide how a
    response is compressed — but both still carry it into the response-cache
    fingerprint.
    """
    token_budget = cfg.max_result_tokens
    cpt = cfg.chars_per_token if cfg.chars_per_token is not None else proxy_cfg.chars_per_token

    if override is not None:
        if override.max_result_chars is not None and override.max_result_tokens is None:
            return override.max_result_chars, None
        if override.max_result_tokens is not None:
            token_budget = override.max_result_tokens
        if override.chars_per_token is not None:
            cpt = override.chars_per_token

    if token_budget is not None:
        # Floored at one char (#977). Both operands are validated positive, so
        # a product below 1 is a small budget, not "no output" — and a 0 here
        # would flow into the compressors as an empty budget whenever
        # ``min_result_retention`` is disabled. At the other end a budget of
        # ``MAX_CHAR_BUDGET`` means the conversion saturated -- the product
        # overflowed, or was simply larger than the ceiling -- so no response
        # meets it and the static char gate stops deciding anything. That is
        # not the same as the call being ungated: under ``unicode`` mode the
        # raw token budget still measures the response. ``mms tune`` reads
        # this same value.
        return max(1, tokens_to_chars(token_budget, cpt)), token_budget
    if "max_result_chars" not in cfg.model_fields_set:
        return proxy_cfg.effective_max_result_chars(), None
    return cfg.max_result_chars, None


def _resolve_config_path_for_completion(
    proxy_init: dict[str, Any] | None, proxy_env: dict[str, Any]
) -> Path:
    """Where the config file lives, per the precedence that names it.

    ``config_path`` is itself configurable, so the completion source cannot ask
    a validated ``ProxyConfig`` for it — that config is what is being built.
    Init kwargs outrank the environment, matching the source order, and the
    field default is the last word. An empty init value is honored, not
    skipped: ``STMConfig(proxy={"config_path": ""})`` resolves to
    ``Path(".")``, and reading the default file instead would complete a server
    out of a file the running config never names. An empty ENVIRONMENT value
    never arrives here — the environment source this reads has already dropped
    it (``drop_empty_env_config_path``, #1624), so the default is read, as the
    build itself does.

    A present value of some other type needs no handling of its own: the field
    is a ``Path``, which pydantic refuses to build from anything but a string
    or a path (``bytes`` included), so such a config fails validation whatever
    this returns.
    """
    for source in (proxy_init, proxy_env):
        if isinstance(source, dict) and "config_path" in source:
            raw = source["config_path"]
            if isinstance(raw, str | Path):
                return Path(raw).expanduser()
    return Path(str(ProxyConfig.model_fields["config_path"].default)).expanduser()


def _completed_entry_validates(file_entry: dict[str, Any], env_entry: dict[str, Any]) -> bool:
    """Whether the file's entry, with the environment's fields on top, stands up.

    The gate on what the completion supplies for one server. When the combined
    entry does not validate — a file field that is invalid on its own, an entry
    a higher-precedence source was already completing — the source supplies no
    file fields for that server, so its outcome is what it would be without
    them. Other servers' entries are judged on their own.

    Asking whether the *environment's* fragment validates alone would be the
    wrong question in both directions: it says "skip" for a per-field override
    of an optional field, where the file has everything else to give
    (``…__GH__COMMAND`` over a file-declared server), and it says "complete" for
    a fragment that a broken file entry then fails.

    The merge is shallow: an environment block replaces the file's block whole,
    where the real layering (settings' ``deep_update``) merges it key by key.
    It decides eligibility only. So an entry it accepts can still fail the real
    layering on an invalid nested value the environment's block hid from it,
    and an entry it rejects for a nested block the environment left incomplete
    could have been completed. A deep merge is not a drop-in fix: this check
    does not see the sources ranked above this one, such as init kwargs or a
    dotenv file, and would refuse an entry whose invalid nested value they
    replace.
    """
    try:
        UpstreamServerConfig.model_validate({**file_entry, **env_entry})
    except Exception:
        return False
    return True


_DRAFT_UPSTREAM_SERVERS: ContextVar[tuple[Path, Mapping[str, Any]] | None] = ContextVar(
    "draft_upstream_servers", default=None
)


@contextmanager
def draft_upstream_servers(path: Path, servers: Mapping[str, Any]) -> Iterator[None]:
    """Have the completion source read *servers* as the ``upstream_servers`` of
    the not-yet-written config at *path*, inside this block only.

    For a command that must resolve a config before it writes the file (#1604):
    ``UpstreamServerCompletionSource`` reads the file, and before the write there
    is none, so a per-field env override of a server the new file declares
    would fail a check the post-write construction passes. Only a completion
    whose resolved path equals *path* sees the draft; every other path reads its
    own file. Meant for one synchronous construction — work started inside the
    block with a copy of the current context (an asyncio task, say) can keep the
    draft after the block exits.
    """
    token = _DRAFT_UPSTREAM_SERVERS.set((path, servers))
    try:
        yield
    finally:
        _DRAFT_UPSTREAM_SERVERS.reset(token)


def _file_upstream_servers(path: Path) -> dict[str, Any]:
    """``upstream_servers`` as the file literally spells it, or ``{}``.

    Deliberately raw and forgiving: this runs during ``STMConfig()``, where a
    broken file must not become a construction failure. Every diagnostic about
    the file — unknown keys, permissions, parse errors — belongs to
    ``load_from_file_with_status``, which reads it again for real. Like that
    read, this one refuses anything but a regular file, so a FIFO at the path
    does not block construction.
    """
    try:
        data = json.loads(read_regular_file(path).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    servers = data.get("upstream_servers")
    return servers if isinstance(servers, dict) else {}


class UpstreamServerCompletionSource(PydanticBaseSettingsSource):
    """Completes a file-declared upstream server that env vars override per field.

    ``MEMTOMEM_STM_PROXY__UPSTREAM_SERVERS__<NAME>__<FIELD>`` is a documented
    override shape, but settings validates the fragment it built from the
    environment on its own, where a server carrying one field has no ``prefix``
    — so overriding one field of a server the FILE declares made ``STMConfig()``
    refuse to construct, naming a field the operator did set in a file the
    process never opened (#835). That killed the server at startup and every
    ``STMConfig()`` in the CLI with it.

    Ordered BELOW the environment source, this supplies the file's entry for
    exactly those server names the environment mentions, so ``deep_update``
    lands the env fields on top and validation sees the completed server —
    the same config the load path would later merge. Servers the environment
    does not mention are NOT supplied: the config-file boundary
    (``docs/configuration.md``) keeps the file's own upstreams arriving through
    ``load_from_file_with_status``, whose warnings have nowhere to go from
    inside a settings source.

    Server names match exactly, without case folding, because settings does not
    fold mapping keys either: the environment always yields a lower-cased name,
    so a file server spelled ``GitHub`` is not completed by ``…__GITHUB__…`` —
    and is not merged with it downstream either, which is the point. Anything
    that goes wrong here yields ``{}``, leaving the pre-#835 behavior.
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
    ) -> None:
        super().__init__(settings_cls)
        self._init_settings = init_settings
        self._env_settings = env_settings

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        # This source contributes a subtree through __call__; the per-field hook
        # is part of the ABC and is never consulted for it.
        raise NotImplementedError

    def __call__(self) -> dict[str, Any]:
        try:
            return self._completion()
        except Exception:
            # A completion is an optimization on the operator's behalf; it must
            # never be the reason a config fails to build.
            logger.debug("Upstream-server completion skipped", exc_info=True)
            return {}

    def _completion(self) -> dict[str, Any]:
        proxy_init = self._init_settings().get("proxy")
        if proxy_init is not None and not isinstance(proxy_init, dict):
            # An explicit `proxy=` object replaces the field wholesale, so there
            # is no env fragment left for the file to complete.
            return {}
        try:
            env_data = self._env_settings()
        except Exception:
            # A malformed complex value; the main build raises it unchanged.
            return {}
        proxy_env = env_data.get("proxy")
        if not isinstance(proxy_env, dict):
            return {}
        env_servers = proxy_env.get("upstream_servers")
        if not isinstance(env_servers, dict):
            return {}
        # A non-mapping env entry replaces the whole server rather than
        # overriding fields of it, so the file has nothing to contribute.
        env_entries = {
            name: entry for name, entry in env_servers.items() if isinstance(entry, dict)
        }
        if not env_entries:
            return {}
        path = _resolve_config_path_for_completion(proxy_init, proxy_env)
        draft = _DRAFT_UPSTREAM_SERVERS.get()
        file_servers = (
            draft[1] if draft is not None and draft[0] == path else _file_upstream_servers(path)
        )
        completion = {}
        for name, env_entry in env_entries.items():
            file_entry = file_servers.get(name)
            if isinstance(file_entry, dict) and _completed_entry_validates(file_entry, env_entry):
                completion[name] = file_entry
        if not completion:
            return {}
        return {"proxy": {"upstream_servers": completion}}


#: ``(mtime, (device, inode))`` of a config file: what ``ProxyConfigLoader``
#: compares to decide the file changed.
ConfigFileState = tuple[float, tuple[int, int]]


def _config_file_state(st: os.stat_result) -> ConfigFileState:
    """The state in *st*: one reading for a path stat and a descriptor's fstat."""
    return st.st_mtime, (st.st_dev, st.st_ino)


def _stat_config_file(path: Path | None) -> ConfigFileState | None:
    """The state of *path* now, or ``None`` when there is nothing to stat."""
    if path is None:
        return None
    try:
        st = path.stat()
    except _PATH_ERRORS:
        return None
    return _config_file_state(st)


@dataclass(frozen=True)
class ConfigFileStamp:
    """The state of a config file, taken at one moment, for ``seed()`` (#1652).

    ``seed()`` used to stat the file when it ran, which records a change that
    landed between the load that produced the seeded config and the seed as
    already loaded. A stamp taken around the load says what the file was when
    that config was read.

    *path* is the path under ``ProxyConfigLoader``'s anchoring rules
    (``None`` when it cannot be expanded); *state* is ``None`` when there was
    nothing to stat, which ``seed()`` records as "not loaded".
    """

    path: Path | None
    state: ConfigFileState | None

    @staticmethod
    def bracket(
        before: ConfigFileStamp,
        after: ConfigFileStamp,
        read: ConfigFileState | None = None,
    ) -> ConfigFileStamp:
        """The stamp to seed with for a load that ran between *before* and *after*.

        *read* is the load's ``ConfigLoadResult.file_state``: the state of the
        file it read, when it read one into the config.

        *before* when every observation agrees: the path did not move, and the
        file read (when there was one) is the one the path named. Otherwise the
        file changed while it was being read, and a change undone since leaves
        the path's state equal to *before* next to content read from the other
        side — the path stamps alone cannot see a switch undone before *after*
        (#1692), which is what *read* is for: "not loaded", so the first
        ``get()`` reads the file again. *read* is taken before the bytes are
        read, so an edit made after it and undone, modification time included,
        before *after* is not seen.
        """
        if before == after and (read is None or read == before.state):
            return before
        return ConfigFileStamp(before.path, None)


class ProxyConfigLoader:
    """mtime- and identity-based hot-reload for proxy config file.

    Env overrides captured at construction time are re-applied on every
    reload so ``MEMTOMEM_STM_PROXY__*`` settings continue to win over file
    contents after the agent edits ``stm_proxy.json`` at runtime.

    The path is held as configured — expanded and made absolute at
    construction, never resolved — and the OS answers for it on every stat
    and load (#1638): ``resolve()`` would swap ``nope/../proxy.json`` for a
    readable sibling, and on 3.12 raise on a symlink loop. A change is the
    file's mtime *or* its identity (device, inode) moving, so a retargeted
    symlink reloads even when both targets share an mtime. A reload is marked
    as loaded only when the path's state taken before it equals the state of
    the descriptor it read (#1692); a path that named another file for the
    read reads as not loaded, and the next ``get()`` reads again. Construction never
    raises; a path that cannot be expanded is retried on every ``get()``, and
    one that cannot be examined reads as unloadable, like a broken file.
    """

    def __init__(
        self, path: Path, env_overrides: EnvOverlayResult | dict[str, Any] | None = None
    ) -> None:
        self._cached: ProxyConfig | None = None
        self._loaded_since_seed = False
        self._mtime: float = 0.0
        self._identity: tuple[int, int] | None = None
        self._env_overrides = env_overrides if env_overrides else None
        self._given = path
        self._path = self._anchor(path)

    @staticmethod
    def _anchor(path: Path) -> Path | None:
        """*path* expanded and absolute, or ``None`` when it cannot be expanded.

        ``None`` rather than *path* itself: ``absolute()`` of an unexpanded
        ``~nosuchuser/c.json`` would name a literal directory under the cwd.
        """
        try:
            expanded = path.expanduser()
        except _PATH_ERRORS:
            return None
        try:
            return expanded.absolute()
        except _PATH_ERRORS:
            # A relative path under a deleted working directory.
            return expanded

    def _file_state(self) -> ConfigFileState | None:
        """``(mtime, (device, inode))`` of the configured file, or ``None``."""
        if self._path is None:
            self._path = self._anchor(self._given)
        return _stat_config_file(self._path)

    @staticmethod
    def stamp(path: Path) -> ConfigFileStamp:
        """The state of *path* now, for ``seed(..., stamp=...)``.

        Taken the way ``get()`` takes it, so the two cannot record different
        things; never raises.
        """
        anchored = ProxyConfigLoader._anchor(path)
        return ConfigFileStamp(anchored, _stat_config_file(anchored))

    def seed(self, config: ProxyConfig, *, stamp: ConfigFileStamp | None = None) -> None:
        """Adopt *config* as the loaded generation.

        Without a *stamp* the file's state is read now, which assumes *config*
        is as new as the file. A *stamp* of the file *config* was loaded from
        (``stamp.path`` is this loader's path) is recorded instead, so a change
        since that load is seen by the next ``get()`` (#1652). A stamp of
        another path says nothing about the file this loader watches and is
        ignored. A stamp whose path could not be expanded records "not loaded":
        that load read nothing, and the path may expand by now.
        """
        self._cached = config
        self._loaded_since_seed = False
        if stamp is None or (stamp.path is not None and stamp.path != self._path):
            state = self._file_state()
        else:
            state = None if stamp.path is None else stamp.state
        if state is None:
            self._mtime, self._identity = -1.0, None
        else:
            self._mtime, self._identity = state

    @property
    def current(self) -> ProxyConfig | None:
        """The last config this loader SEEDED or successfully LOADED, no stat().

        Identity ("is the snapshot I pinned still the newest generation?") is
        the only question this answers, and answering it must not itself be a
        filesystem read — the callers are the ones avoiding those (#871).

        Deliberately NOT "the last object ``get()`` returned": the unseeded
        fallbacks (missing file, unparseable file) build a config per call and
        do not record it, because recording one would have to advance state
        the parse-failure retry contract depends on staying unadvanced. Those
        loaders answer ``None`` here even after handing a config out, which
        reads as "no generation to compare against" — the safe answer for an
        identity check, since a caller that cannot establish staleness must
        not act as if it had. ``ProxyManager`` seeds in ``__init__``, so its
        loader always has one.
        """
        return self._cached

    @property
    def loaded_since_seed(self) -> bool:
        """Whether ``get()`` has adopted a file load since the last ``seed()``, no stat().

        ``current`` cannot answer this: after a seed it is the seeded config
        until a load replaces it, and nothing about the object says which. A
        later failed load keeps the adopted config, and this answer with it
        (#1691).
        """
        return self._loaded_since_seed

    def get(self) -> ProxyConfig:
        state = self._file_state()
        if state is None:
            if self._cached is not None:
                return self._cached
            return (
                ProxyConfig.load_from_file(
                    self._path or self._given, env_overrides=self._env_overrides
                )
                or self._env_only_config()
            )
        mtime, identity = state
        if mtime != self._mtime or identity != self._identity or self._cached is None:
            # missing_ok=False: the file existed at the stat above, so a load
            # that finds it gone must not hand back the env/default rebuild —
            # it would be cached under the stat()ed state, and the same file
            # coming back unchanged would read as already loaded (#1653).
            result = ProxyConfig.load_from_file_with_status(
                self._path or self._given,
                env_overrides=self._env_overrides,
                missing_ok=False,
            )
            if result.config is not None:
                self._cached = result.config
                self._loaded_since_seed = True
                if result.file_state == state:
                    self._mtime = mtime
                    self._identity = identity
                else:
                    # The file read is not in the state stat()ed above
                    # (#1692): another file switched in after the stat, or this
                    # one edited in between — and maybe switched back or undone
                    # since, which no later stat of the path would see. The
                    # newest read stays served; only the "loaded" mark is
                    # withheld, so the next get() reads the file again.
                    self._mtime, self._identity = -1.0, None
            else:
                # Don't advance _mtime on parse failure: the next get() must
                # retry instead of treating the broken file as up-to-date,
                # otherwise a fix that lands within filesystem mtime
                # granularity (or before any other write) would be ignored.
                # The same holds for a file the load found missing, which
                # carries no error and so no warning here.
                if result.error is not None:
                    logger.warning("Proxy config parse failed; keeping previous config")
        # An unseeded loader whose first load failed has nothing cached, and
        # every caller does attribute access on the result — hand back a config
        # rather than None. _mtime stays unadvanced above, so the next get()
        # still retries the broken file.
        return self._cached if self._cached is not None else self._env_only_config()

    def _env_only_config(self) -> ProxyConfig:
        """Defaults for an unseeded loader with nothing loadable, env applied.

        A broken file must not be the one condition that drops
        ``MEMTOMEM_STM_PROXY__*``: this class promises they win over file
        contents, and the sibling OSError branch above honors them through
        ``load_from_file``. Bare defaults here would make the SAME environment
        mean different things depending on whether the file is missing (env
        applied) or unparseable (env silently gone).
        """
        overlay = _as_overlay(self._env_overrides)
        fragment = overlay.fragment if overlay is not None else None
        if fragment:
            try:
                return ProxyConfig.model_validate(fragment)
            except ValidationError:
                # The overlay itself is unusable; defaults are all that is
                # left. Logged because a silently dropped override is the
                # dark-failure mode this branch exists to close.
                logger.warning("Environment config overrides are invalid; using defaults")
        return ProxyConfig()

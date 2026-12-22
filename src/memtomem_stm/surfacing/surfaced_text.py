"""Surfaced text that reports where STM placed its text around the response."""

from __future__ import annotations

from typing import Any

_JOINER = "\n\n"


class SurfacedText(str):
    """A response with STM text placed before and/or after it.

    The value is what the agent receives: ``before``, the response and
    ``after``, each joined to the next by a blank line. An empty ``before`` or
    ``after`` is left out with its joiner; the response is always kept, even
    when it is ``""`` (the structured path surfaces around ``""``, so its value
    is the block with the joiner beside it). The parts travel beside the
    value, so the proxy can put STM's text into blocks of its own without
    reading the boundary back from the string (#1669).

    Each part holds the bytes the value contains for it, as a plain ``str``:
    never the caller's object, so a ``DeliveryText`` or ``CachedResponse``
    response does not ride along. The parts are read-only, and copies and
    pickles are rebuilt through the constructor, so they cannot come to
    disagree with the value.
    """

    __slots__ = ("_parts",)
    _parts: tuple[str, str, str]

    def __new__(cls, response: str, *, before: str = "", after: str = "") -> SurfacedText:
        # Each part is formatted once, as the f-string this replaces did, and
        # pinned to an exact ``str`` before anything else reads it: the value
        # is joined from the stored parts, so the two cannot differ.
        parts = (_rendered(before), _rendered(response), _rendered(after))
        value = parts[1]
        if parts[0]:
            value = parts[0] + _JOINER + value
        if parts[2]:
            value = value + _JOINER + parts[2]
        obj = super().__new__(cls, value)
        object.__setattr__(obj, "_parts", parts)
        return obj

    @property
    def before(self) -> str:
        """Text placed before the response, ``""`` when none."""
        return self._parts[0]

    @property
    def response(self) -> str:
        """The response the text was placed around."""
        return self._parts[1]

    @property
    def after(self) -> str:
        """Text placed after the response, ``""`` when none."""
        return self._parts[2]

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild, self._parts)


def added_chars(surfaced: str, response: str) -> int | None:
    """How many characters STM placed around ``response`` to make ``surfaced``.

    The added text's own length, without the blank-line joiner (as ``mms hook``
    records it), so it does not depend on how the response was delivered. ``0``
    when nothing was added. ``None`` when the engine's result does not say: a
    plain ``str`` that differs from the response, or a ``SurfacedText`` around
    other text. The size is not guessed from the string.
    """
    if isinstance(surfaced, SurfacedText):
        if surfaced.response != response:
            return None
        return len(surfaced.before) + len(surfaced.after)
    # ``str``'s own comparison, not one a custom engine's subclass overrides.
    return 0 if str.__eq__(response, surfaced) is True else None


def _rendered(part: str) -> str:
    """``part`` as ``f"{part}"`` renders it, as an exact ``str``."""
    return str.__str__(format(part, ""))


def _rebuild(before: str, response: str, after: str) -> SurfacedText:
    return SurfacedText(response, before=before, after=after)

"""``SurfacedText``: surfaced text that carries where STM placed its text (#1669)."""

from __future__ import annotations

import copy
import pickle

import pytest

from memtomem_stm.proxy.cache import CachedResponse
from memtomem_stm.proxy.delivery import DeliveryText
from memtomem_stm.surfacing.surfaced_text import SurfacedText

_BLOCK = "<surfaced-memories>\nfact\n</surfaced-memories>"


def _parts(value: SurfacedText) -> tuple[str, str, str]:
    return value.before, value.response, value.after


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"before": _BLOCK}, f"{_BLOCK}\n\nbody"),
        ({"after": _BLOCK}, f"body\n\n{_BLOCK}"),
        ({"before": "a", "after": "b"}, "a\n\nbody\n\nb"),
        ({}, "body"),
    ],
    ids=["before", "after", "both", "neither"],
)
def test_value_is_the_parts_joined_by_a_blank_line(kwargs, expected):
    value = SurfacedText("body", **kwargs)
    assert str.__str__(value) == expected
    assert _parts(value) == (kwargs.get("before", ""), "body", kwargs.get("after", ""))


@pytest.mark.parametrize("kwargs", [{"before": _BLOCK}, {"after": _BLOCK}], ids=["pre", "post"])
def test_empty_response_keeps_the_joiner(kwargs):
    # The structured path surfaces around "" and reads the memory block back
    # from the joined value, so the joiner must stay where the f-string put it.
    value = SurfacedText("", **kwargs)
    assert str.__str__(value) == (f"{_BLOCK}\n\n" if "before" in kwargs else f"\n\n{_BLOCK}")


@pytest.mark.parametrize(
    "response",
    [
        DeliveryText("chunk", {"kind": "progressive"}),
        CachedResponse("cached", meta={"m": 1}),
    ],
    ids=["delivery", "cached"],
)
def test_parts_are_plain_str(response):
    value = SurfacedText(response, after=_BLOCK)
    assert [type(p) for p in _parts(value)] == [str, str, str]
    assert value.response == response


def test_response_part_is_the_rendered_bytes():
    class Shown(str):
        def __format__(self, spec: str) -> str:
            return "displayed"

    value = SurfacedText(Shown("raw"), after="x")
    assert str.__str__(value) == "displayed\n\nx"
    assert value.response == "displayed"


def test_a_part_is_formatted_once():
    # ``__format__`` may return a ``str`` subclass with a ``__format__`` of its
    # own; the f-string this replaced applied only the first.
    class Second(str):
        def __format__(self, spec: str) -> str:
            return "second"

    class First(str):
        def __format__(self, spec: str) -> str:
            return Second("first")

    value = SurfacedText(First("raw"), after="x")
    assert str.__str__(value) == f"{First('raw')}\n\nx" == "first\n\nx"
    assert type(value.response) is str and value.response == "first"
    copied = pickle.loads(pickle.dumps(value))
    assert str.__str__(copied) == "first\n\nx"


@pytest.mark.parametrize("name", ["before", "response", "after", "_parts", "other"])
def test_parts_are_read_only(name):
    value = SurfacedText("body", after=_BLOCK)
    with pytest.raises(AttributeError):
        setattr(value, name, "")
    with pytest.raises(AttributeError):
        delattr(value, name)
    assert _parts(value) == ("", "body", _BLOCK)


def test_no_instance_dict():
    with pytest.raises(TypeError):
        vars(SurfacedText("body", after=_BLOCK))


@pytest.mark.parametrize(
    "roundtrip",
    [copy.copy, copy.deepcopy]
    + [
        (lambda v, p=p: pickle.loads(pickle.dumps(v, protocol=p)))
        for p in range(pickle.HIGHEST_PROTOCOL + 1)
    ],
    ids=["copy", "deepcopy"] + [f"pickle{p}" for p in range(pickle.HIGHEST_PROTOCOL + 1)],
)
def test_copies_keep_value_parts_and_read_only(roundtrip):
    original = SurfacedText(DeliveryText("chunk", {"kind": "progressive"}), before="a", after="b")
    copied = roundtrip(original)
    assert type(copied) is SurfacedText
    assert str.__str__(copied) == str.__str__(original)
    assert _parts(copied) == _parts(original)
    with pytest.raises(AttributeError):
        copied.after = ""  # type: ignore[misc]

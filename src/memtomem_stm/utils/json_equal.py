"""Equality of parsed JSON values."""

from __future__ import annotations

from typing import Any


def json_equal(left: Any, right: Any) -> bool:
    """Whether two parsed JSON values are the same VALUE.

    Not Python's ``==``, which folds ``True`` into ``1`` and ``False`` into
    ``0`` — JSON has no such identity, and two records that disagree about a
    boolean field are two different records however Python compares them. Not
    a comparison of serialized forms either, which would split ``1`` from
    ``1.0``: JSON has one number type, and the writer's own round-trip can
    change which side of that a value lands on.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            json_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if type(left) is not type(right):
        return False
    return bool(left == right)

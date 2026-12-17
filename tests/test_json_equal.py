"""``json_equal``: equality of parsed JSON values, where a boolean is no number."""

import json

import pytest

from memtomem_stm.utils.json_equal import json_equal


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (1, True),
        (0, False),
        (1.0, True),
        ({"n": 1}, {"n": True}),
        ({"o": {"n": 0}}, {"o": {"n": False}}),
        ([1], [True]),
        ([[0]], [[False]]),
        ([{"n": 1}], [{"n": True}]),
    ],
    ids=json.dumps,
)
def test_a_boolean_never_equals_a_number(left, right):
    assert left == right  # Python's own answer, which this function must not give
    assert not json_equal(left, right)
    assert not json_equal(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (1, 1.0),
        ({"n": 1}, {"n": 1.0}),
        ([1, {"n": 2.0}], [1.0, {"n": 2}]),
        (True, True),
        (None, None),
        ("a", "a"),
        ({}, {}),
        ([], []),
        ({"a": 1, "b": [True, None]}, {"b": [True, None], "a": 1}),
    ],
    ids=json.dumps,
)
def test_equal_json_values(left, right):
    assert json_equal(left, right)
    assert json_equal(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (1, 2),
        (True, False),
        (1, "1"),
        (0, None),
        (False, None),
        ("", None),
        ({}, []),
        ({"a": 1}, {}),
        ({"a": None}, {}),
        ({"a": 1}, {"b": 1}),
        ([1], [1, 1]),
        ([1, 2], [2, 1]),
    ],
    ids=json.dumps,
)
def test_different_json_values(left, right):
    assert not json_equal(left, right)
    assert not json_equal(right, left)

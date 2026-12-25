"""``truncate`` on a JSON object whose long strings overflow (#1846, #1879)."""

from __future__ import annotations

import json

import pytest

from memtomem_stm.proxy.compression import (
    _MAX_JSON_DEPTH,
    TruncateCompressor,
    auto_select_strategy,
)
from memtomem_stm.proxy.config import CompressionStrategy


def _cut(text: str, max_chars: int, min_chars: int = 0) -> str:
    return TruncateCompressor(min_chars=min_chars).compress(text, max_chars=max_chars)


def _json_or_none(text: str) -> dict | None:
    try:
        return json.loads(text)
    except ValueError:
        return None


class TestCompressor:
    def test_every_key_and_short_value_survives_at_every_budget_that_holds_them(self):
        data = {
            "stdout": 'line "one"\n한글 ' * 200,
            "stderr": "",
            "exit_code": 1,
            "note": "n" * 78,  # 80 with its quotes: the longest value kept whole
            "trace": "at f()\\n" * 300,
            "ok": False,
            "none": None,
            "error": "assertion failed",
        }
        text = json.dumps(data, ensure_ascii=False)
        least = len(json.dumps({**data, "stdout": "...", "trace": "..."}, ensure_ascii=False))
        for budget in range(least, len(text)):
            out = _cut(text, budget)
            assert budget - 5 <= len(out.rstrip()) == len(out) <= budget
            kept = json.loads(out)
            assert list(kept) == list(data)
            for key in data.keys() - {"stdout", "trace"}:
                # As JSON: ``False == 0`` and ``True == 1`` in Python.
                assert json.dumps(kept[key]) == json.dumps(data[key]), (budget, key)
            for key in ("stdout", "trace"):
                if kept[key] != data[key]:
                    assert kept[key].endswith("..."), (budget, key)
                    assert data[key].startswith(kept[key][:-3]), (budget, key)
        assert _json_or_none(_cut(text, least - 1)) is None

    def test_long_strings_share_the_room(self):
        """The longest one comes first here; it must not be the one left out."""
        data = {"error": "FATAL" + "a" * 4995, "log1": "b" * 4500, "log2": "c" * 4500, "id": "7"}
        kept = json.loads(_cut(json.dumps(data), 9000))
        sizes = [len(kept[key]) for key in ("error", "log1", "log2")]
        assert min(sizes) > 2900
        assert max(sizes) - min(sizes) <= 1
        assert kept["error"].startswith("FATAL")

    def test_room_a_shorter_string_does_not_need_goes_to_the_longer_one(self):
        data = {"log": "a" * 5000, "error": "b" * 300, "exit_code": 1}
        out = _cut(json.dumps(data), 2000)
        kept = json.loads(out)
        assert kept["error"] == data["error"]
        assert len(out) == len(out.rstrip()) == 2000

    def test_nested_values_are_kept_whole_at_every_budget_that_holds_them(self):
        """Including a nested string far past the length that is cut at the top."""
        data = {
            "body": "line\n" * 300,
            "labels": [{"name": "bug", "ids": [1, 2]}, {"name": "p1", "ids": []}],
            "user": {"login": "a", "bio": "b" * 200, "ok": None},
            "state": "open",
        }
        text = json.dumps(data)
        least = len(json.dumps({**data, "body": "..."}))
        for budget in range(least, len(text)):
            out = _cut(text, budget)
            assert budget - 5 <= len(out) <= budget
            kept = json.loads(out)
            assert list(kept) == list(data)
            for key in ("labels", "user", "state"):
                assert json.dumps(kept[key]) == json.dumps(data[key]), (budget, key)
            if kept["body"] != data["body"]:
                assert kept["body"].endswith("...")
                assert data["body"].startswith(kept["body"][:-3])
        assert _json_or_none(_cut(text, least - 1)) is None

    @pytest.mark.parametrize("over", [0, 1])
    def test_nesting_past_the_limit_is_cut_by_position(self, over):
        """The object itself is one level of the limit every tier shares."""
        depth = _MAX_JSON_DEPTH - 1 + over
        nested = "[" * depth + "]" * depth
        text = '{"log": "' + "x y " * 1000 + '", "deep": ' + nested + ', "exit_code": 1}'
        out = _cut(text, 2000)
        if over:
            assert "(truncated, original:" in out
        else:
            assert nested in out
            assert out.endswith('"exit_code": 1}')

    @pytest.mark.parametrize("char", ["\x01", "\n", '"', "\\", "\u2028", "😀", "한"])
    def test_a_cut_never_splits_an_escape(self, char):
        data = {"a": char * 200, "b": "x" + char * 200, "ok": True}
        text = json.dumps(data, ensure_ascii=False)
        for budget in range(40, len(text)):
            out = _cut(text, budget)
            assert budget - 5 <= len(out.rstrip()) == len(out) <= budget
            assert _cut(text, budget, min_chars=budget) == out.ljust(budget)
            kept = json.loads(out)
            assert kept["ok"] is True
            for key in ("a", "b"):
                if kept[key] != data[key]:
                    assert kept[key].endswith("...")
                    assert data[key].startswith(kept[key][:-3])

    def test_long_starts_past_80_serialized_chars(self):
        assert _json_or_none(_cut(json.dumps({f"k{i}": "x" * 78 for i in range(3)}), 200)) is None
        assert _json_or_none(_cut(json.dumps({f"k{i}": "x" * 79 for i in range(3)}), 200))
        # Escapes count: 40 newlines take 82 characters.
        assert json.loads(_cut(json.dumps({"a": "\n" * 40, "b": 1}), 60))["b"] == 1

    def test_an_object_that_fits_once_rewritten_is_whole_and_not_padded(self):
        data = {"log": "한" * 100, "ok": True}
        out = _cut(json.dumps(data), 200, min_chars=200)
        assert out == json.dumps(data, ensure_ascii=False)

    @pytest.mark.parametrize(
        "text",
        [
            '{"log": "%s"}',
            '{"log": "%s", "meta": {"n": 9007199254740993.0}}',
            '{"log": "%s", "meta": {"n": "FAIL", "n": "OK"}}',
            '{"log": "%s", "tags": ["\\ud800"]}',
            '{"ok": true, "meta": {"log": "%s"}}',
            '["%s", 1]',
            '{"n": 9007199254740993.0, "log": "%s"}',
            '{"n": 1.00, "log": "%s"}',
            '{"n": -0, "log": "%s"}',
            '{"n": 1e-400, "log": "%s"}',
            '{"n": 1e400, "log": "%s"}',
            '{"n": NaN, "log": "%s"}',
            '{"n": "FAIL", "n": "OK", "log": "%s"}',
            '{"n": 1' + "0" * 99 + ', "log": "%s"}',
            '{"\\ud800": "FAIL", "\\\\ud800": "OK", "log": "%s"}',
            '{"n": "\\ud800", "log": "%s"}',
        ],
        ids=[
            "one_key",
            "nested_precision",
            "nested_duplicate_key",
            "nested_surrogate",
            "nested_long_string_only",
            "list_root",
            "precision",
            "trailing_zero",
            "negative_zero",
            "underflow",
            "overflow",
            "nan",
            "duplicate_key",
            "long_number",
            "surrogate_key",
            "surrogate_value",
        ],
    )
    def test_the_source_text_is_cut_as_before(self, text):
        text = text.replace("%s", "x y " * 1000)
        out = _cut(text, 1000)
        assert out.startswith(text[:200])
        assert "(truncated, original:" in out

    def test_json_whitespace_around_the_object(self):
        text = "\n " + json.dumps({"log": "x y " * 1000, "exit_code": 1}) + "\r\n"
        assert json.loads(_cut(text, 1000))["exit_code"] == 1

    def test_auto_still_picks_truncate(self):
        text = json.dumps({"log": "x" * 5000, "exit_code": 1})
        assert auto_select_strategy(text, max_chars=1000) == CompressionStrategy.TRUNCATE

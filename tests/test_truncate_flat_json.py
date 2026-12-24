"""``truncate`` on a flat JSON object whose long strings overflow (#1846)."""

from __future__ import annotations

import json

import pytest

from memtomem_stm.proxy.compression import TruncateCompressor, auto_select_strategy
from memtomem_stm.proxy.config import CompressionStrategy


def _cut(text: str, max_chars: int) -> str:
    return TruncateCompressor().compress(text, max_chars=max_chars)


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
            assert len(out) == budget
            assert len(out) - len(out.rstrip()) <= 5  # one escape, ``\\u0001``
            kept = json.loads(out)
            assert list(kept) == list(data)
            for key in data.keys() - {"stdout", "trace"}:
                assert kept[key] == data[key], (budget, key)
            for key in ("stdout", "trace"):
                assert data[key].startswith(kept[key].removesuffix("..."))
        assert _json_or_none(_cut(text, least - 1)) is None

    def test_long_starts_past_80_serialized_chars(self):
        assert _json_or_none(_cut(json.dumps({f"k{i}": "x" * 78 for i in range(3)}), 200)) is None
        assert _json_or_none(_cut(json.dumps({f"k{i}": "x" * 79 for i in range(3)}), 200))

    @pytest.mark.parametrize(
        "text",
        [
            '{"log": "%s"}',
            '{"log": "%s", "exit_code": 1, "tags": []}',
            '{"log": "%s", "exit_code": 1, "meta": {}}',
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
            "nested_list",
            "nested_dict",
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

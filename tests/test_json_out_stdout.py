"""``dumps_for_stdout``: readable on a UTF-8 stdout, ASCII on any other (#1872).

A ``--json`` document is echoed to a stdout this package does not choose. One
that is not UTF-8 either rejects a character (``UnicodeEncodeError``, no
document) or, under a lossy error handler, writes another one. The ASCII form
parses to the same value on both.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from memtomem_stm.utils import json_out


class _Stdout:
    def __init__(self, encoding: Any) -> None:
        self.encoding = encoding


class _NoEncoding:
    pass


@pytest.mark.parametrize("name", ["utf-8", "UTF-8", "utf8", "utf_8", "cp65001"])
def test_a_utf8_stdout_keeps_the_text(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(sys, "stdout", _Stdout(name))

    assert json_out.stdout_is_utf8()
    assert json_out.dumps_for_stdout({"name": "문서"}) == '{"name": "문서"}'


@pytest.mark.parametrize(
    "stdout",
    [
        _Stdout("cp1252"),
        # Encodes Korean, and is still not UTF-8: no encoding is tried.
        _Stdout("cp949"),
        _Stdout("shift_jis"),
        _Stdout("ascii"),
        _Stdout("ANSI_X3.4-1968"),
        _Stdout("utf-8-sig"),
        _Stdout("utf-16"),
        _Stdout("no-such-codec"),
        _Stdout("utf\x008"),
        _Stdout(None),
        _Stdout(5),
        _Stdout(b"utf-8"),
        _NoEncoding(),
        None,
    ],
    ids=[
        "cp1252",
        "cp949",
        "shift_jis",
        "ascii",
        "ansi-x3.4",
        "utf-8-sig",
        "utf-16",
        "unknown-codec",
        "nul-in-name",
        "encoding-none",
        "encoding-int",
        "encoding-bytes",
        "no-attribute",
        "no-stdout",
    ],
)
@pytest.mark.parametrize("value", ["문서", "😀", "caf\u00e9", "lone\udcff"])
def test_any_other_stdout_gets_ascii_with_the_same_value(
    monkeypatch: pytest.MonkeyPatch, stdout: Any, value: str
) -> None:
    payload = {"name": value}
    readable = json_out.dumps(payload, ensure_ascii=False)
    monkeypatch.setattr(sys, "stdout", stdout)

    text = json_out.dumps_for_stdout(payload)

    assert not json_out.stdout_is_utf8()
    assert text.isascii()
    assert json.loads(text) == json.loads(readable)


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_formatting_arguments_reach_the_serializer(
    monkeypatch: pytest.MonkeyPatch, encoding: str
) -> None:
    payload = {"b": "문서", "a": 1}
    monkeypatch.setattr(sys, "stdout", _Stdout(encoding))

    text = json_out.dumps_for_stdout(payload, indent=2, sort_keys=True, allow_nan=False)

    assert text == json_out.dumps(
        payload, indent=2, sort_keys=True, allow_nan=False, ensure_ascii=encoding != "utf-8"
    )
    with pytest.raises(ValueError):
        json_out.dumps_for_stdout({"n": float("nan")}, allow_nan=False)


def test_the_form_is_not_the_callers_to_choose() -> None:
    """A second ``ensure_ascii`` would let one site opt back out."""
    with pytest.raises(TypeError):
        json_out.dumps_for_stdout({}, ensure_ascii=False)  # type: ignore[call-arg]

"""Text output on a stream whose encoding cannot carry every character (#1901, #1915).

The text half of what ``utils/json_out.dumps_for_stdout`` does for ``--json``.
Stdout's encoding is the caller's choice: redirected on Windows it is often
cp1252 or cp949. The first lacks ``문``, the second lacks the em dash of STM's
own sentences, and either ended a report in ``UnicodeEncodeError``.

A report is prose and commands, and the two need different answers. Prose is
shown with ``\\uXXXX`` for what the encoding rejects (:func:`install_text_stdout`). A command
printed to be pasted cannot be: escaped, it names another server or file. So
the code that renders one calls :func:`note_command`, and the code that prints
the text passes it through :func:`for_stdout` or :func:`for_stderr`, which swaps
the command for a diagnostic and leaves the sentence around it. Rendering does
not know where its result goes: the two streams can have different encodings,
and a ``--json`` document gets the string as it is.

Stderr needs only the second half. Python opens it with ``backslashreplace``, so
nothing fails there, but an escaped command is as wrong as on stdout.
"""

from __future__ import annotations

import codecs
import sys
from typing import Any

from memtomem_stm.utils.json_out import stdout_is_utf8

ERRORS = "memtomem-stm-text"

# Rendered command → what to print in its place.
_commands: dict[str, str] = {}


def _escape(error: UnicodeError) -> tuple[str, int]:
    """``\\uXXXX`` per UTF-16 unit, as ``_disp`` and JSON spell it.

    Not ``backslashreplace``: its ``\\xXX`` and ``\\UXXXXXXXX`` are no JSON
    escapes, and a report can quote a value as JSON.
    """
    if not isinstance(error, UnicodeEncodeError):
        raise error
    units = error.object[error.start : error.end].encode("utf-16-be", "surrogatepass")
    pairs = zip(units[::2], units[1::2], strict=True)
    return "".join(f"\\u{high:02X}{low:02X}" for high, low in pairs), error.end


def install_text_stdout() -> None:
    """Escape what stdout's encoding rejects, instead of raising or losing it.

    Call it before the command writes. ``reconfigure`` resets the encoder: on a
    stream already written to, ``utf-8-sig`` emits a second BOM and
    ``iso2022_jp`` forgets which character set it had switched to. So a stream
    that has the handler is left alone, for a process that runs two commands.
    """
    _commands.clear()  # an earlier command's
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is None or stdout_is_utf8() or sys.stdout.errors == ERRORS:
        return
    codecs.register_error(ERRORS, _escape)
    reconfigure(errors=ERRORS)


def note_command(command: str, instead: str) -> None:
    """Remember a rendered command for :func:`for_stdout` and :func:`for_stderr`.

    No stream is asked here: the text may go to either one, and under a setup
    command's ``--json`` both are a capture. A command can hold a server's
    ``env``; it stays in memory until the next command starts.
    """
    if not command.isascii():
        _commands[command] = instead


def for_stdout(text: str) -> str:
    """``text`` without the noted commands that stdout cannot carry."""
    return _for_stream(sys.stdout, text)


def for_stderr(text: str) -> str:
    """:func:`for_stdout` for text that goes to stderr."""
    return _for_stream(sys.stderr, text)


def _for_stream(stream: Any, text: str) -> str:
    if text.isascii() or _carries(stream, text):
        return text
    # Longest first: one command can be the start of another.
    for command in sorted(_commands, key=len, reverse=True):
        if command in text and not _carries(stream, command):
            text = text.replace(command, _commands[command])
    return text


def _carries(stream: Any, text: str) -> bool:
    """Whether ``text`` comes back from the stream's encoding as it was.

    Encoding without an error is not enough: ``shift_jis`` writes ``¥`` as a
    backslash. A stream without an encoding is captured text, and Click writes
    UTF-8 to a stream that claims ASCII.
    """
    encoding = getattr(stream, "encoding", None)
    if not isinstance(encoding, str):
        return True
    try:
        if codecs.lookup(encoding).name == "ascii":
            return True
        return text.encode(encoding).decode(encoding) == text
    except UnicodeError:
        return False
    except LookupError:
        return True

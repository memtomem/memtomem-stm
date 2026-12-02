"""An event-loop exception handler that reports without the exception's text.

asyncio hands the loop's exception handler what nobody else observed: a task
or future whose exception was never retrieved, a callback that raised, and —
on Python 3.14 — a failure that lands in a ``shield``-ed future after its
waiter stopped waiting, even when that failure is retrieved elsewhere. The
default handler logs the context at ERROR on the ``asyncio`` logger with the
``repr()`` of the future, task or handle in the message. A task's repr ends in
``exception=<repr of the exception>``, and a handle's repr shows its
callback's arguments, so the text of an upstream error — a URL query, an
argument, part of a header — reaches the log even though STM's formatter
withholds the traceback's messages (#1086). Withholding the traceback cannot
fix a message.

:func:`redacting_exception_handler` reads only the context's ``message`` and
``exception``, maps the message to an owned category, and reports the
exception as :func:`exception_summary`'s fixed vocabulary, as the rest of STM
does (#1082, #1644). Every other context key is ignored.

It is installed at loop creation, by :func:`new_redacting_loop` as the loop
factory, on the loops STM owns: the stdio server's, the daemon's and the
standalone hook's. A loop keeps it until it is closed, so work that outlives a
lifespan — an operation abandoned at teardown, a task failing at
``asyncio.run()`` shutdown — is still covered. An embedding host that runs
``app_lifespan`` on its own loop keeps its own handler; this one is importable
for such a host.

Not covered: what asyncio logs without going through the exception handler.
In debug mode (``PYTHONASYNCIODEBUG=1`` or ``loop.set_debug(True)``), its
slow-callback warning names the slow callback directly on the ``asyncio``
logger: as the task's repr when the callback is a task step, which for a
finished task includes its exception, and otherwise as the handle. Debug-mode
reports that do go through the exception handler are still redacted.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any

from memtomem_stm.utils.redact import exception_summary

logger = logging.getLogger(__name__)

# asyncio's own literal messages (CPython 3.12-3.14), passed through as the
# category. Only these: anything else is built from reprs or chosen by a
# library, and is not logged.
_LITERAL_MESSAGES = frozenset(
    {
        "Accept failed on a socket",
        "Cancelling a future failed",
        "Cancelling an overlapped future failed",
        "Error calling eof_received()",
        "Error on reading from the event loop self pipe",
        "Failed to unregister the wait handle",
        "Fatal error on SSL protocol",
        "Fatal error on pipe transport",
        "Fatal error on transport",
        "Fatal read error on datagram transport",
        "Fatal read error on pipe transport",
        "Fatal read error on socket transport",
        "Fatal write error on datagram transport",
        "Fatal write error on pipe transport",
        "Fatal write error on socket transport",
        "Pipe accept failed",
        "Task was destroyed but it is pending!",
        "Unhandled error in exception handler",
        "Unhandled exception in client_connected_cb",
        "Unknown exception in SIGCHLD handler",
        "protocol.pause_writing() failed",
        "protocol.resume_writing() failed",
        "socket.accept() out of system resource",
        "unhandled exception during asyncio.run() shutdown",
    }
)

# Messages asyncio builds as ``<prefix> <repr ...>``: only the prefix is kept.
_MESSAGE_PREFIXES = (
    "Exception in callback",
    "an error occurred during closing of asynchronous generator",
)

# Messages asyncio builds as ``<class name><suffix>``. The class is the
# future's (``Task``, ``Future``, a subclass) or, for Python 3.14's ``shield``,
# the exception's — chosen by whoever raised, so it is dropped too.
_MESSAGE_SUFFIXES = (
    " exception was never retrieved",
    " exception in shielded future",
)

UNCLASSIFIED = "unclassified loop exception"
FALLBACK_LINE = "event loop reported an exception; its details could not be summarized"


# Looked up, never returned: the value handed back is always this module's own
# string, so a ``str`` subclass that compares equal cannot choose what is logged.
_CANONICAL = {message: message for message in _LITERAL_MESSAGES}


def _category(message: object) -> str:
    # Exactly ``str``: a subclass can override the comparisons below.
    if type(message) is not str:
        return UNCLASSIFIED
    canonical = _CANONICAL.get(message)
    if canonical is not None:
        return canonical
    for suffix in _MESSAGE_SUFFIXES:
        if message.endswith(suffix):
            return suffix.lstrip()
    for prefix in _MESSAGE_PREFIXES:
        if message.startswith(prefix):
            return prefix
    return UNCLASSIFIED


def _redacted_line(context: dict[str, Any]) -> str:
    category = _category(context.get("message"))
    exc = context.get("exception")
    if isinstance(exc, BaseException):
        return f"{category}: {exception_summary(exc)}"
    return category


class _Detached(Exception):
    """Stands in for whatever exception is being handled while the record is logged."""


def log_detached(log: logging.Logger, level: int, msg: str, *args: object) -> None:
    """Log without chaining the exception being handled to a sink's error, and never raise.

    If a log sink fails, ``logging.Handler.handleError`` prints the sink's
    error (while ``logging.raiseExceptions`` is true, the default), and Python
    chains whatever was being handled to it as ``__context__`` — so a failure a
    caller logs only as a summary, from inside the ``except`` that caught it,
    would be printed in full. Logging inside the handling of a fresh exception
    whose own context is cut makes that chain end here. A log call that raises
    is swallowed: the callers are an exception handler and threads whose
    escaping exception is printed with its text.
    """
    try:
        raise _Detached
    except _Detached as detached:
        detached.__context__ = None
        detached.__traceback__ = None
        try:
            log.log(level, msg, *args, stacklevel=2)
        except BaseException:
            pass


def _emit(line: str) -> None:
    """Log *line* for the handler: asyncio calls it inside the ``except`` that
    caught a callback's failure, and ``asyncio.run()`` itself may be running
    inside a caller's ``except`` (see :func:`log_detached`). A raising log call
    must not reach the loop: its fallback would log the raw context this
    handler exists to keep out."""
    log_detached(logger, logging.ERROR, "%s", line)


def redacting_exception_handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """Log *context* as an owned category and the exception's summary, nothing else.

    Never raises: an exception escaping a custom handler makes asyncio log the
    raw context through its default handler. The record is logged before this
    returns, so a report made on a loop's last turn is not lost when the loop
    closes.
    """
    try:
        try:
            line = _redacted_line(context)
        except BaseException:
            line = FALLBACK_LINE
        _emit(line)
    except BaseException:
        pass


_HANDLER_FAILED = "Unhandled error in exception handler"


def _redacting_default(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """The loop's fallback, redacted too.

    asyncio calls a custom handler inside the failing task's or handle's
    ``contextvars.Context``. When that context is already entered — a failed
    task dropped while its own context is current — entering it fails before
    the custom handler runs, and asyncio reports *that* failure through
    ``default_exception_handler`` with the original report under ``context``:
    the exception and the task repr included. The original report is what is
    summarized.
    """
    try:
        message = context.get("message")
        inner = context.get("context")
        if type(message) is str and message == _HANDLER_FAILED and type(inner) is dict:
            context = inner
    except BaseException:
        # Left as it is: the handler's own guards turn an unreadable context
        # into the fixed fallback line. Raising here would make asyncio log
        # the escaping exception with its traceback.
        pass
    redacting_exception_handler(loop, context)


def new_redacting_loop() -> asyncio.AbstractEventLoop:
    """A new event loop that reports every exception through :func:`redacting_exception_handler`.

    For ``asyncio.run(..., loop_factory=...)`` and AnyIO's asyncio backend
    option of the same name. The handler is installed, and the loop's own
    fallback (``default_exception_handler``) is replaced with the redacting
    one, which asyncio uses when calling the handler itself fails.
    """
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(redacting_exception_handler)
    # An instance attribute: ``call_exception_handler`` looks it up on the loop.
    setattr(loop, "default_exception_handler", functools.partial(_redacting_default, loop))
    return loop

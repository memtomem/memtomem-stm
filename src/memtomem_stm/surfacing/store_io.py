"""The worker thread that keeps feedback-store SQLite off the event loop.

:class:`~memtomem_stm.surfacing.feedback_store.FeedbackStore` writes are cheap
when nothing else holds the database — 0.03 ms for a typical ``mark_surfaced``
— but the write lock is file-wide across every process pointing at
``stm_feedback.db``: the proxy's own store, ``mms tune``'s retention purge, a
second daemon. A write that has to wait one of those out spends the
connection's ``busy_timeout`` (3 s) inside a blocking C call, and on the event
loop that freezes *everything*: the other surfacing calls the daemon admitted
concurrently (#874), and the ``asyncio.timeout_at`` timers that exist to shed
requests whose client already gave up. Sending those writes here is what keeps
the loop answering while one of them waits (#996).

One worker, deliberately:

- **Its own executor, not** ``asyncio.to_thread``'s default pool. That pool is
  shared with the proxy's ``compress()`` and would put a feedback write behind
  an unrelated CPU-bound batch — the same coupling that delayed prompt upstream
  responses until the call timeout in #956.
- **A single thread**, so writes execute in submission order and the row order
  on disk matches the order the engine asked for. Concurrency here would buy
  nothing anyway: they all contend for one write lock.

The thread is created on first use and reclaimed at interpreter shutdown like
any other executor's, so there is no lifecycle to plumb through callers. A
process that never surfaces starts it only for the store close at teardown.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, TypeVar

from memtomem_stm.utils.loop_exceptions import log_detached
from memtomem_stm.utils.redact import exception_summary
from memtomem_stm.utils.sqlite_tuning import BUSY_TIMEOUT_MS

logger = logging.getLogger(__name__)

_EXECUTOR_THREAD_PREFIX = "stm-feedback-io"

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()

T = TypeVar("T")

MAX_QUEUED_WRITES = 64
"""Ceiling on writes waiting on the worker, awaited and queued alike.

A store nobody can write to — a peer holding it for minutes, a dead disk —
would otherwise let this queue grow at call rate: every caller stops waiting
after its own ceiling, but what it queued stays. Same shape and reason as the
background-task ceiling in ``ProxyManager`` (#868). Refusing is the honest
answer at that point: a best-effort write is dropped, and a write a caller
awaits raises, which is the same degradation those callers already handle for
a store that failed.
"""

_queued = 0
_queued_lock = threading.Lock()


class StoreWriteQueueFull(RuntimeError):
    """Raised instead of queueing past :data:`MAX_QUEUED_WRITES`."""


def queued_writes() -> int:
    """How many writes are queued or running on the worker."""
    with _queued_lock:
        return _queued


def _enqueue(fn: Callable[..., T], args: tuple[Any, ...]) -> Future[T]:
    global _queued
    with _queued_lock:
        if _queued >= MAX_QUEUED_WRITES:
            raise StoreWriteQueueFull(f"{_queued} feedback-store writes already queued")
        _queued += 1
    try:
        future = feedback_io_executor().submit(fn, *args)
    except BaseException:
        _release_slot()
        raise
    future.add_done_callback(lambda _f: _release_slot())
    return future


def _release_slot(*_args: Any) -> None:
    global _queued
    with _queued_lock:
        _queued -= 1


def feedback_io_executor() -> ThreadPoolExecutor:
    """Return the shared single-thread executor for feedback-store I/O."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix=_EXECUTOR_THREAD_PREFIX
            )
        return _executor


def worker_started() -> bool:
    """Whether the shared executor is currently installed.

    It is installed by the first write, or by a store close at teardown, and
    uninstalled when it is retired. Lets the engine's drain skip starting a
    thread purely to watch it exit — the common case for a process that never
    surfaced.
    """
    with _executor_lock:
        return _executor is not None


STORE_WRITE_BUDGET_SECONDS = BUSY_TIMEOUT_MS / 1000.0 + 2.0
"""How long a caller waits for its own store write before giving up on it.

Derived from the store's own lock budget, not from the LTM timeout the rest of
a surfacing call is measured against: what this bounds is waiting out another
writer of ``stm_feedback.db``, which is what ``busy_timeout`` covers, plus
slack for a couple of those queued ahead on the single worker. Tying it to
``surfacing.timeout_seconds`` would make an operator who tightens the LTM
budget start seeing "store busy" answers from a database that is merely being
written by its neighbour.
"""

STORE_CLOSE_BUDGET_SECONDS = 2.0
"""How long a teardown waits for the store close it queued on the worker."""


async def close_store_on_worker(
    close: Callable[[], None], *, timeout: float = STORE_CLOSE_BUDGET_SECONDS
) -> None:
    """Close a store after the writes already queued for it, off the event loop.

    Closing from the event loop takes the store's writer lock, which an
    in-flight write holds for as long as its statement runs — a peer process
    holding the database, or a wide retention ``DELETE``. That wait is not
    bounded by anything, and it lands at exactly the moment a shutdown is
    trying to finish. So the close holds a slot on the FIFO worker instead: it
    starts after every write queued before it on that executor, and no write
    queued after it there starts until it has returned. (A write still running
    on an executor another teardown retired is not ordered by this; the close
    then waits for the store's lock.) The close itself runs on a dedicated thread
    while the worker is parked in that slot. The wait here is bounded: past
    *timeout* the close still happens, just not before this returns.

    The contract (#1695):

    - **One runner.** ``close`` is called on the close thread and nowhere
      else, so it runs at most once — and exactly once unless that thread
      cannot start, in which case the ``RuntimeError`` propagates and the store
      stays open until exit.
    - **Never on the loop**, even with no worker installed: one that another
      teardown retired can still be running a write that holds the store's
      lock.
    - **Deadline.** *timeout* bounds the asynchronous wait only. Starting the
      thread, queueing the slot, retiring the executor (which runs dropped
      writes' done callbacks inline) and logging — a debug line, and the
      close's failure if it was already recorded — happen around it, so the
      call as a whole has no hard bound. Past the deadline the executor
      is retired, as before: the writes still queued are dropped, and so is
      the slot if it has not started, which lets the close go ahead behind
      the write in flight.
    - **Failure.** A close the wait sees finish with an ``Exception`` raises
      it here, ``TimeoutError`` included. One that finishes with any other
      ``BaseException`` — a group mixing a cancellation with a failure, say —
      is logged once by this module as its summary and the call returns: it
      came from the close thread, not from this caller, and raising it would
      pass the teardown callers' ``except Exception`` (#1713). Neither retires
      the executor; only a close that succeeded does. When the deadline
      expires or the wait is interrupted, cancellation included, the close's
      failure, whether already recorded or still to come, is logged once by
      this module as its summary, never with its text.
    - **Cancellation** ends the wait and nothing else: the slot stays queued,
      the close still runs in its turn, and its failure is logged.
    - **Overlapping teardowns.** A slot that another teardown's
      :func:`shutdown_worker` drops lets the close go ahead at once. Only the
      executor that took this slot is retired here; one a later write created
      stays.

    Known limits. If the host loop stops for good before this coroutine
    resumes — closed without cancelling it first, which ``asyncio.run`` does
    not do — a failure of the close is logged only when the loop was already
    closed as the close finished. At interpreter exit, a close whose slot was
    dropped runs on a daemon thread and may not finish; one whose slot is
    running parks the worker, which exit joins, so exit waits for it.
    """
    executor = feedback_io_executor()
    closer = _Closer(close, asyncio.get_running_loop())
    try:
        closer.start()
    except BaseException:
        # Nothing is queued yet; retiring keeps exit from draining the queue
        # for a store that is not going to be closed. If the thread launched
        # before start() was interrupted, it must not wait for a slot that
        # will never come.
        closer.detach()
        closer.go.set()
        _retire(executor)
        raise
    try:
        slot = executor.submit(closer.hold_worker)
        # Fires on completion and on cancellation: a slot dropped from the
        # queue must still let the close go ahead.
        slot.add_done_callback(closer.release)
    except Exception:
        # Shut down concurrently, or its thread could not start. Without a
        # slot there is nothing to wait for. Should the item have been queued
        # before a failed thread start, running it later only waits out the
        # close.
        closer.go.set()
    except BaseException:
        # Interrupted mid-submit: the slot may or may not be queued, and may
        # have no callback. The close thread is already waiting; let it go.
        closer.detach()
        closer.go.set()
        raise
    try:
        # Not wait_for(shield(...)): on Python 3.14 a cancelled shield reports
        # a late failure to the loop's exception handler. This future never
        # carries an exception anyway.
        done, _ = await asyncio.wait({closer.finished}, timeout=timeout)
    except BaseException:
        # Cancellation, or anything else unwinding the wait (an interrupt, the
        # coroutine being closed): the caller is gone either way.
        closer.detach()
        raise
    if not done:
        closer.detach()
        _retire(executor)
        log_detached(logger, logging.DEBUG, "Feedback store close not done by its deadline")
        return
    failure = closer.take_failure()
    if failure is not None:
        # As before: a close that failed in time leaves the worker installed,
        # so writes queued behind it — possibly for another store — still run.
        # Classified by its real type, the way ``except Exception`` matches.
        if issubclass(type(failure), Exception):
            raise failure
        # Not this caller's cancellation or interrupt: the close thread's.
        _log_close_failure(failure)
        return
    _retire(executor)


_UNSUMMARIZED = "an exception that could not be summarized"


def _summary(exc: BaseException) -> str:
    """:func:`exception_summary`, or a fixed line when summarizing fails.

    The fallback is a literal rather than the type's name: a metaclass can make
    reading ``__name__`` raise too.
    """
    try:
        return exception_summary(exc)
    except BaseException:
        return _UNSUMMARIZED


def _mark_done(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


class _Closer:
    """One store close: the thread that runs it, and who reports its failure.

    The thread waits for :attr:`go` — set when the close's slot reaches the
    worker, or when the slot is dropped or could not be queued — then calls
    ``close``. It never lets an exception escape: one reaching
    ``threading.excepthook`` would be printed with its text. ``BaseException``
    because a group that mixes a cancellation with a real failure is not an
    ``Exception``.

    While the caller waits, a failure is kept for it (:meth:`take_failure`).
    Once it has stopped waiting (:meth:`detach`), whichever side comes second
    logs the failure as its summary: the thread, if the close finishes later,
    or :meth:`detach`, if it had already finished. One lock orders the two.
    The thread also logs it when the loop it would report to is closed.
    """

    def __init__(self, close: Callable[[], None], loop: asyncio.AbstractEventLoop) -> None:
        self._close = close
        self._loop = loop
        self.go = threading.Event()
        self._closed = threading.Event()
        self.finished: asyncio.Future[None] = loop.create_future()
        self._lock = threading.Lock()
        self._waited_for = True
        self._failure: BaseException | None = None

    def start(self) -> None:
        threading.Thread(
            target=self._run, name=f"{_EXECUTOR_THREAD_PREFIX}-close", daemon=True
        ).start()

    def hold_worker(self) -> None:
        """The close's slot on the worker: let the close start, and keep the
        worker until it has returned, so no later write runs before it."""
        self.go.set()
        self._closed.wait()

    def release(self, _slot: Future[None]) -> None:
        """Slot done-callback. Can run under the executor's shutdown lock, so
        it sets an event and nothing else."""
        self.go.set()

    def _run(self) -> None:
        self.go.wait()
        failure: BaseException | None = None
        try:
            self._close()
        except BaseException as exc:
            failure = exc
        finally:
            self._closed.set()
        with self._lock:
            if not self._waited_for:
                owned = True
            else:
                self._failure = failure
                owned = False
        if not owned:
            try:
                self._loop.call_soon_threadsafe(_mark_done, self.finished)
                return
            except RuntimeError:
                # The loop is closed: the caller is not coming back for it.
                with self._lock:
                    self._waited_for = False
                    failure, self._failure = self._failure, None
        if failure is not None:
            _log_close_failure(failure)

    def take_failure(self) -> BaseException | None:
        """For the caller the wait returned to: the close's exception, now its own."""
        with self._lock:
            self._waited_for = False
            failure, self._failure = self._failure, None
        return failure

    def detach(self) -> None:
        """The caller stops waiting; a failure already kept is logged now."""
        with self._lock:
            self._waited_for = False
            failure, self._failure = self._failure, None
        if failure is not None:
            _log_close_failure(failure)


def _log_close_failure(exc: BaseException) -> None:
    log_detached(logger, logging.WARNING, "Feedback store close failed: %s", _summary(exc))


def log_close_failure(log: logging.Logger, level: int, msg: str, exc: BaseException) -> None:
    """For a teardown caller: log *exc*, which :func:`close_store_on_worker`
    raised, with *msg* formatted around its summary (one ``%s``).

    The same guarantees as this module's own failure lines: never the
    exception's text — not as a traceback, and not chained to the error a
    failing sink prints from inside the caller's ``except`` — and it never
    raises, even when summarizing does, so the rest of the teardown runs.
    """
    log_detached(log, level, msg, _summary(exc))


def shutdown_worker(*, wait: bool = False) -> None:
    """Stop accepting writes and drop the ones that have not started.

    Called only from a teardown, and the dropping is the point. Executor
    threads are not daemons, so the interpreter's exit handler joins this one;
    leaving a queue in front of it would hand a wait to process exit that
    grows with the queue — up to a lock budget per write against a database a
    peer is holding. What is dropped is telemetry and rows for calls that have
    already answered, and the store they were headed for is closing.

    What this cannot do is stop the write already executing. Exit still joins
    the worker for that one, bounded by the statement itself: ``busy_timeout``
    caps a lock wait, and a sweep is bounded by its rows.

    A caller awaiting a dropped write sees ``CancelledError``, which its
    cancellation path already handles; at teardown there is no such caller.

    The module returns to its initial state, so a later write — a fresh server
    in the same process, the next test — starts a new worker rather than
    finding a dead one.
    """
    with _executor_lock:
        executor = _executor
    if executor is not None:
        _retire(executor, wait=wait)


def _retire(executor: ThreadPoolExecutor, *, wait: bool = False) -> None:
    """Shut *executor* down, and uninstall it only if it is still the current one.

    A teardown retires the executor that accepted its close. If another
    teardown already retired that one and a later write installed a
    replacement, the replacement stays.
    """
    global _executor
    with _executor_lock:
        if _executor is executor:
            _executor = None
    executor.shutdown(wait=wait, cancel_futures=True)


def submit_store_write(fn: Callable[..., T], /, *args: Any) -> Future[T]:
    """Queue *fn* on the worker without waiting for it.

    For the best-effort writes whose result nobody reads (fault counters,
    diagnostics, the retention sweeps). The caller owns the returned future:
    it must consume the exception — asyncio never sees it — and should keep a
    reference until it completes so shutdown can wait on what is outstanding.

    Raises :class:`StoreWriteQueueFull` once the worker is that far behind.
    """
    return _enqueue(fn, args)


async def run_off_loop(fn: Callable[..., T], /, *args: Any) -> T:
    """Run *fn* on the worker and await its result, unshielded.

    Cancelling the awaiting task cancels a still-queued call outright — it
    never runs — while one already executing runs to completion with its
    result discarded. Only for work a caller may freely abandon; anything
    whose in-memory consequences have already happened wants
    :func:`await_store_write`.
    """
    return await asyncio.get_running_loop().run_in_executor(feedback_io_executor(), fn, *args)


async def await_store_write(
    fn: Callable[..., T],
    /,
    *args: Any,
    timeout: float | None = None,
    on_abandoned_failure: Callable[[], None] | None = None,
) -> T:
    """Run *fn* on the worker, keeping it once queued and bounding the wait.

    The write is kept because the wait never cancels what it waits on: by the
    time these run the caller's in-memory state already assumes the row
    exists, so letting a cancellation
    drop a still-queued write would leave the process acting on a row that
    never landed. A cancellation still reaches the caller — only the write
    survives it.

    The bound is for the queue, not the statement (``busy_timeout`` covers
    that): one FIFO worker means this call waits for everything ahead of it,
    including another caller's retention sweep. A write that outlives
    *timeout* still lands; the caller stops waiting and degrades as it would
    for a failed write. One that lands as the timer fires, before this
    coroutine resumes, is returned rather than timed out.

    Raises :class:`StoreWriteQueueFull` rather than joining a queue already at
    its ceiling — the caller degrades as it would for a write that failed.
    *timeout* defaults to :data:`STORE_WRITE_BUDGET_SECONDS`.

    *on_abandoned_failure* runs, on the loop, when a write this call stopped
    waiting for (timeout or cancellation) later raises. It does not run for a
    write that lands, nor for one ``shutdown_worker`` cancels before it
    starts, nor when the loop closes first — so a count kept with it is a
    lower bound.
    """
    # Read at call time, not bound as a default, so a test can shrink the
    # budget without every caller having to pass one.
    budget = STORE_WRITE_BUDGET_SECONDS if timeout is None else timeout
    future = asyncio.wrap_future(_enqueue(fn, args))
    try:
        # Not wait_for(shield(...)): on Python 3.14 a cancelled shield reports
        # its inner future's late failure to the loop's exception handler, even
        # once that failure has been retrieved (#1695). asyncio.wait cancels
        # nothing, so it keeps the write without a shield.
        # A budget of zero or less times a pending write out at once. wait_for
        # yielded once first, so a cancellation already queued could win
        # there; here the TimeoutError does.
        if budget <= 0 and not future.done():
            raise TimeoutError
        done, _ = await asyncio.wait({future}, timeout=max(budget, 0))
        if not done:
            raise TimeoutError
        # Inside the try, as under wait_for: a write that raises TimeoutError
        # or is dropped by shutdown_worker takes the branch below, which the
        # holdout callers count on.
        return future.result()
    except (asyncio.CancelledError, asyncio.TimeoutError):
        # Retrieve whatever it ends up raising, so asyncio does not report it as
        # a never-retrieved exception.
        future.add_done_callback(
            functools.partial(_consume_abandoned_write, on_failure=on_abandoned_failure)
        )
        raise


def _consume_abandoned_write(
    future: "asyncio.Future[Any]", *, on_failure: Callable[[], None] | None = None
) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        # The summary, not the exception: its message can quote the row's
        # values or a path (#1678).
        log_detached(
            logger, logging.DEBUG, "Abandoned feedback-store write failed: %s", _summary(exc)
        )
        if on_failure is not None:
            try:
                on_failure()
            except Exception as callback_exc:
                log_detached(
                    logger,
                    logging.DEBUG,
                    "Abandoned-write failure callback raised: %s",
                    _summary(callback_exc),
                )

"""Filesystem helpers shared across the proxy.

``atomic_write_text`` — see PR #115 for the original ``_save`` it was
extracted from. Centralising the temp + ``os.replace`` pattern keeps the
third re-implementation of it from showing up. ``open_regular_file`` and
``read_regular_file`` are the one read for files an operator can point
anywhere: the policy bundle (#1622), the proxy config (#1638), and the
selection dataset and telemetry log (#1649). ``open_regular_file_for_append``
is the write side, for the selection telemetry writer (#1661).
"""

from __future__ import annotations

import errno
import io
import logging
import os
import stat as stat_module
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

# Windows ``MoveFileEx`` retry budget. The wall-clock ceiling is approximate —
# Windows' default timer resolution is ~15.6 ms, so each ``time.sleep(0.005)``
# typically rounds up to one tick. Real worst case is closer to 150 ms than
# 50 ms; treat the budget as "low enough to not stall a hot-path write" rather
# than a hard SLA.
_WIN_REPLACE_ATTEMPTS = 10
_WIN_REPLACE_BACKOFF_S = 0.005

logger = logging.getLogger(__name__)

_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)


def _not_a_regular_file() -> OSError:
    return OSError(errno.EINVAL, "not a regular file")


@contextmanager
def open_regular_file(path: Path) -> Iterator[IO[bytes]]:
    """Open *path* for binary reading only if it is a regular file.

    A FIFO with no writer blocks a plain ``open()`` (#1622, #1649), and a device
    such as ``/dev/zero`` never ends. The type is checked before the open, so a
    special file already in place is never opened, and again on the opened
    descriptor, so one swapped in after the first check is refused too; the
    non-blocking open is what lets that second check run on a FIFO. A device
    swapped in between the two checks is still opened, and its ``open()`` can
    block if its driver ignores ``O_NONBLOCK``.

    A refused file raises ``OSError(EINVAL, "not a regular file")``, so callers
    that already handle a failed read handle it too.

    Nothing between ``os.open`` and ``os.close`` owns the descriptor: ``os.fdopen``
    raises on a directory's fd without closing it, so the handle is made with
    ``closefd=False`` and the one ``finally`` closes the fd.
    """
    if not stat_module.S_ISREG(os.stat(path).st_mode):
        raise _not_a_regular_file()
    fd = os.open(path, _OPEN_FLAGS)
    try:
        if not stat_module.S_ISREG(os.fstat(fd).st_mode):
            raise _not_a_regular_file()
        with os.fdopen(fd, "rb", closefd=False) as handle:
            yield handle
    finally:
        os.close(fd)


def read_regular_file(path: Path) -> bytes:
    """Return the bytes of *path*, refusing anything but a regular file.

    See :func:`open_regular_file`.
    """
    with open_regular_file(path) as handle:
        return handle.read()


def read_regular_file_with_stat(path: Path) -> tuple[bytes, os.stat_result]:
    """:func:`read_regular_file`, plus the ``fstat`` of the descriptor it read.

    The stat describes the file the bytes came from, whatever *path* names by
    the time the caller looks again. It is taken before the read, so a write
    that lands during or after the read is seen by a later stat whose mtime
    differs from the one returned (a write undone with its mtime, or within the
    filesystem's timestamp granularity, is not). A stat taken after the read
    would carry that write's mtime next to the bytes from before it.
    """
    with open_regular_file(path) as handle:
        info = os.fstat(handle.fileno())
        return handle.read(), info


# The append flags callers used before this helper, plus O_NONBLOCK. No
# O_BINARY: adding it would change the bytes a Windows append writes.
_APPEND_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NONBLOCK", 0)


def open_regular_file_for_append(path: Path, mode: int = 0o600) -> int:
    """Open *path* for appending, creating it with *mode*, only if it is a regular file.

    Returns the raw descriptor; the caller owns it from here. A write-only open
    of a FIFO with no reader blocks (#1661), so the write side is checked the
    way :func:`open_regular_file` checks the read side. A special file already
    at the path is refused before any open, so a device is never opened. The
    opened descriptor is checked again, which refuses a FIFO swapped in after
    the first check while a reader holds it open. Both raise
    ``OSError(EINVAL, "not a regular file")``, and every refusal after the
    open closes the descriptor first.

    Not covered: a FIFO swapped in with no reader makes the non-blocking open
    itself fail with ``ENXIO`` (still an ``OSError``, no descriptor exists),
    and a device swapped in between the checks is opened, which can block if
    its driver ignores ``O_NONBLOCK``. A dangling symlink reads as missing, so
    its target is created, as with a plain ``O_CREAT`` open.

    ``O_NONBLOCK`` stays set on the returned descriptor; writes and ``fsync``
    on a regular file ignore it.
    """
    try:
        info = os.stat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat_module.S_ISREG(info.st_mode):
            raise _not_a_regular_file()
    fd = os.open(path, _APPEND_FLAGS, mode)
    try:
        if not stat_module.S_ISREG(os.fstat(fd).st_mode):
            raise _not_a_regular_file()
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_regular_text(path: Path, encoding: str = "utf-8") -> str:
    """``Path.read_text`` for a file an operator can point anywhere.

    Refuses anything but a regular file as :func:`open_regular_file` does, and
    otherwise reads what ``read_text`` reads: the same universal-newline
    translation (``\\r\\n`` and a bare ``\\r`` become ``\\n``) and the same
    ``UnicodeDecodeError`` for bytes *encoding* cannot decode.
    """
    with open_regular_file(path) as handle:
        return io.TextIOWrapper(handle, encoding=encoding).read()


# Symlinks the walk below follows before it reports a loop, like the OS's own
# bound on symlink traversal (40 on Linux; macOS uses 32).
_MAX_LINK_STEPS = 40


def unreachable_parent_step(expanded: Path) -> OSError | None:
    """The OS's error for a ``..`` of *expanded* it cannot step through, else ``None``.

    For a spelling the OS could not open, such as one ``_examine_config_path``
    in ``proxy.config`` found absent. Non-strict
    ``Path.resolve()`` drops a ``..`` lexically once a component before it
    cannot be reached (missing, a file, a directory without search
    permission), also inside the target of a dangling symlink it follows. The
    spelling then resolves to a file the OS never reaches through it, which the
    CLI would read and write while the server reads the path as missing (#1719).

    Every judgement is an OS call on a prefix of the spelling as written: each
    ``..`` is stepped through by ``os.stat`` of the prefix ending in it, and a
    dangling symlink (``os.stat`` through it finds no entry) has its target
    spliced in, the way ``resolve()`` follows it; any other refusal of a link
    (``ELOOP``, ``EACCES``) is the OS's answer, returned as is.

    From ``_cli_config_reading`` only ``FileNotFoundError`` and
    ``NotADirectoryError`` come back: the OS walks a path left to right, so
    when it answers ENOENT or ENOTDIR for the whole spelling no prefix can
    answer EACCES or ELOOP (those already fail ``_examine_config_path``). The
    other branches guard a direct call and a path that changes mid-walk.

    Always ``None`` on Windows: Win32 normalizes ``..`` lexically before it
    looks anything up, so ``resolve()`` already reads such a spelling as the OS
    does, and a stat of ``missing\\sub\\..`` would refuse a file ``init``
    can create. Extended-length (``\\\\?\\``) paths skip that normalization
    and are not examined. Never raises.
    """
    if sys.platform == "win32":
        return None
    try:
        parts = list(expanded.parts)
        links = 0
        i = 0
        while i < len(parts):
            prefix = Path(*parts[: i + 1])
            if parts[i] == "..":
                try:
                    os.stat(prefix)
                except OSError as exc:
                    return exc
            elif os.path.islink(prefix):
                try:
                    os.stat(prefix)
                except (FileNotFoundError, NotADirectoryError):
                    links += 1
                    if links > _MAX_LINK_STEPS:
                        return OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(expanded))
                    target = prefix.parent / os.readlink(prefix)
                    parts = [*target.parts, *parts[i + 1 :]]
                    i = 0
                    continue
                except OSError as exc:
                    # The OS refuses this link outright (ELOOP past its own
                    # symlink limit, EACCES): splicing a target in would walk
                    # a path the OS never takes.
                    return exc
            i += 1
    except OSError as exc:  # ``readlink`` of a link removed mid-walk
        return exc
    except ValueError:  # an embedded NUL: ``_examine_config_path`` reports it
        return None
    return None


def atomic_write_text(
    path: Path,
    content: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    ensure_parent: bool = True,
    parent_mode: int = 0o700,
    durable: bool = False,
) -> None:
    """Atomically write ``content`` to ``path``.

    Writes to a sibling temp file in the same directory (so the rename is
    atomic on POSIX — same filesystem) and ``os.replace``\\ s onto the
    target. Concurrent readers either see the previous contents or the
    new ones, never a partially-written file. The proxy's hot-reload
    watcher (mtime-based) and the auto-indexer both rely on this; a
    half-written read produces a JSONDecodeError or a corrupt index entry
    that is hard to attribute back to the writer.

    Failure during the temp write removes the temp and re-raises, so the
    target is left untouched.

    Raises the OS's own error, before anything is created, for a path with a
    ``..`` the OS cannot step through, also inside a symlink's target.

    :param path: Destination path. ``~`` is expanded and the path is
        resolved before the write so callers can pass user-relative paths.
    :param content: Text payload.
    :param encoding: Text encoding (default ``utf-8``).
    :param mode: If set, ``chmod`` is applied to the temp file *before*
        the rename so the final file is never observable at a permissive
        mode. Use ``0o600`` for sensitive configs.
    :param ensure_parent: When True (default), create missing parent
        directories with ``parent_mode``. Pass False when the caller has
        already prepared the parent and does not want its mode rewritten.
    :param parent_mode: Mode for created parent directories. Only used
        when ``ensure_parent`` is True.
    :param durable: When True, ``fsync`` the temp file before the rename
        and ``fsync`` the parent directory after it (POSIX), so the write
        survives power loss / kernel panic — not just a process crash. The
        default ``os.replace`` guards against process crash already; the
        rename can otherwise become durable before the data blocks, leaving
        a truncated file after an unclean shutdown. Costs a disk flush per
        write, so it is opt-in: pass ``durable=True`` from config/state
        writers (single sources of truth that ``mms init`` refuses to
        recreate), leave it off for high-frequency hot-path writers.
    """
    expanded = path.expanduser()
    try:
        os.stat(expanded)
    except OSError:
        # The caller may have read this spelling as absent. ``resolve()`` below
        # could still name an existing file, by dropping a ``..`` the OS cannot
        # step through, and the write would replace it.
        step = unreachable_parent_step(expanded)
        if step is not None:
            raise step from None
    except ValueError:  # an embedded NUL: ``resolve()`` reports it
        pass
    resolved = expanded.resolve()
    if ensure_parent:
        resolved.parent.mkdir(parents=True, exist_ok=True, mode=parent_mode)
    fd, tmp_path = tempfile.mkstemp(
        prefix=resolved.name + ".",
        suffix=".tmp",
        dir=str(resolved.parent),
    )
    tmp = Path(tmp_path)
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(content)
            if durable:
                # Flush Python + libc buffers, then force the data blocks to
                # disk BEFORE the rename, so os.replace can't make the new
                # name durable ahead of the content it points at.
                f.flush()
                os.fsync(f.fileno())
        if mode is not None:
            try:
                tmp.chmod(mode)
            except OSError:
                pass
        _replace_with_windows_retry(tmp, resolved)
        if durable:
            fsync_dir(resolved.parent)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def fsync_dir(directory: Path) -> bool:
    """``fsync`` ``directory`` so a name created or renamed in it is durable.

    An ``fsync`` on a file descriptor flushes that file's contents, not the
    directory entry naming it — so bytes can be durable under a name a crash
    undoes. Returns whether the directory is now known to be durable.

    Windows has no directory descriptor to sync and no API promising this
    separately, so there the file flush IS the whole guarantee available and
    this reports success rather than calling every such write unconfirmed on
    the platform.

    Never raises. Callers differ in what they do with the answer: an atomic
    replace has already landed and only hardens with this, while an append
    that a human is waiting on reports "unconfirmed" rather than success.
    """
    if sys.platform == "win32":  # pragma: no cover - POSIX-only durability step
        return True
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        logger.debug("failed to open directory for fsync", exc_info=True)
        return False
    durable = True
    try:
        os.fsync(dir_fd)
    except OSError:
        logger.debug("failed to fsync directory", exc_info=True)
        durable = False
    finally:
        try:
            os.close(dir_fd)
        except OSError:
            logger.debug("failed to close directory fd", exc_info=True)
    return durable


def _replace_with_windows_retry(src: Path, dst: Path) -> None:
    """``os.replace`` with a brief retry loop on Windows.

    On Windows, ``MoveFileEx`` (the syscall behind ``os.replace``) raises
    ``PermissionError`` (``WinError 5``) when another process has ``dst``
    open without ``FILE_SHARE_DELETE`` — and Python's ``open()`` does not
    pass that flag. A concurrent reader (e.g. the auto-index watcher
    re-reading the same file ``atomic_write_text`` is replacing) holds a
    sub-millisecond handle that briefly blocks the rename. The rename
    itself stays NTFS-atomic; we just ride out the transient conflict.

    Scope intentionally narrow: only ``PermissionError`` (``WinError 5``)
    is retried. ``WinError 32`` (sharing violation under AV scans, etc.)
    has a similar transient pattern but isn't observed in CI today; widen
    the catch only when a concrete failure appears.
    """
    if sys.platform != "win32":
        os.replace(src, dst)
        return
    for attempt in range(_WIN_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _WIN_REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_WIN_REPLACE_BACKOFF_S)

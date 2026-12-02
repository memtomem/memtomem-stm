"""Opening a lock file whose first byte another process already holds.

On Windows ``open_lock_fd`` writes one byte into a zero-length lock file,
because ``msvcrt.locking`` locks bytes from the current position. Two openers
of a fresh file can both see it empty; once the first has written and locked
the byte, the second's write lands in a locked range and fails with
``PermissionError``. That opener must still get an fd, so the lock attempt —
not the open — decides who owns the lock (#1248).
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from memtomem_stm.daemon import locking as daemon_locking
from memtomem_stm.daemon.locking import (
    LockProbe,
    probe_existing_lifetime_lock,
    probe_lifetime_lock,
)
from memtomem_stm.utils import locking
from memtomem_stm.utils.locking import (
    NotARegularFileError,
    open_lock_fd,
    release_lock,
    try_lock,
    try_lock_strict,
    unlock,
)
from helpers import _symlink, held_empty_lock


def _failing_write(exc: OSError, seen: list[int]):
    def write(fd: int, data: bytes) -> int:
        seen.append(fd)
        raise exc

    return write


def test_locked_initialising_write_still_returns_the_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.lock"
    path.touch()
    seen: list[int] = []
    with monkeypatch.context() as m:
        m.setattr(locking.os, "name", "nt")
        m.setattr(
            locking.os, "write", _failing_write(PermissionError(errno.EACCES, "locked"), seen)
        )
        fd = open_lock_fd(path)
    try:
        assert seen == [fd]
        assert os.lseek(fd, 0, os.SEEK_CUR) == 0
    finally:
        os.close(fd)


def test_other_initialising_write_failure_closes_the_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.lock"
    path.touch()
    seen: list[int] = []
    with monkeypatch.context() as m:
        m.setattr(locking.os, "name", "nt")
        m.setattr(locking.os, "write", _failing_write(OSError(errno.EIO, "io"), seen))
        with pytest.raises(OSError) as raised:
            open_lock_fd(path)
    assert raised.value.errno == errno.EIO
    assert len(seen) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(seen[0])
    assert closed.value.errno == errno.EBADF


@pytest.mark.parametrize("create", [True, False], ids=["creating", "existing-only"])
def test_open_succeeds_while_another_process_holds_the_empty_file(
    tmp_path: Path, create: bool
) -> None:
    """Both ways of opening: the one that may create the file, and the one
    that only opens a file already there (the holder made it)."""
    path = tmp_path / "x.lock"
    with held_empty_lock(path):
        fd = open_lock_fd(path, create=create)
        try:
            assert try_lock(fd) is False
            with probe_lifetime_lock(path) as state:
                assert state is LockProbe.HELD
            assert probe_existing_lifetime_lock(path) is LockProbe.HELD
        except BaseException:
            os.close(fd)
            raise
    try:
        assert try_lock(fd) is True
        unlock(fd)
        other = open_lock_fd(path, create=create)
        try:
            assert try_lock(other) is True
        finally:
            release_lock(other)
    finally:
        os.close(fd)


# ── opening only what is already there (#1421) ───────────────────────────────


def test_existing_only_open_creates_neither_the_file_nor_its_directory(tmp_path: Path) -> None:
    path = tmp_path / "not-there" / "x.lock"
    with pytest.raises(FileNotFoundError):
        open_lock_fd(path, create=False)
    assert probe_existing_lifetime_lock(path) is None
    assert list(tmp_path.iterdir()) == []

    # The control: the default still makes both.
    release_lock(open_lock_fd(path))
    assert path.is_file()


def test_existing_lock_probe_reports_free_and_holds_nothing_afterwards(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"
    path.touch()
    before = path.stat()

    assert probe_existing_lifetime_lock(path) is LockProbe.FREE

    # Released on return: the next taker gets it.
    fd = open_lock_fd(path)
    try:
        assert try_lock(fd) is True
    finally:
        release_lock(fd)
    if os.name != "nt":
        # Nothing was written either (Windows prepares byte 0 of an empty file).
        assert path.stat().st_size == before.st_size == 0


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege")
def test_existing_lock_probe_does_not_create_the_target_of_a_dangling_link(
    tmp_path: Path,
) -> None:
    """``O_CREAT`` follows a link and creates what it points at; then the
    probe that asked "is this held" answers "free" about a file it just made."""
    target = tmp_path / "target"
    link = tmp_path / "x.lock"
    link.symlink_to(target)

    assert probe_existing_lifetime_lock(link) is None
    assert not target.exists()

    # The control: this is what the creating probe does with the same link.
    with probe_lifetime_lock(link) as state:
        assert state is LockProbe.FREE
    assert target.exists()


def test_existing_lock_probe_reports_a_file_it_cannot_open_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.lock"
    path.touch()

    def refuse(path: Path, **kwargs: bool) -> int:
        raise PermissionError(errno.EACCES, "denied")

    monkeypatch.setattr(daemon_locking, "_open_lock_fd", refuse)

    assert probe_existing_lifetime_lock(path) is LockProbe.UNKNOWN


# ── a lock that is not taken is not always a lock that is held (#1421) ───────


def test_strict_attempt_reports_contention_as_not_acquired(tmp_path: Path) -> None:
    """The one failure that means "held", on every platform: the holder is
    another process, as a daemon would be."""
    path = tmp_path / "x.lock"
    with held_empty_lock(path):
        fd = open_lock_fd(path, create=False)
        try:
            assert try_lock_strict(fd) is False
            assert try_lock(fd) is False
        finally:
            os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="replaces fcntl.flock")
@pytest.mark.parametrize("code", [errno.ENOTSUP, errno.ENOLCK, errno.EIO])
def test_a_lock_attempt_that_fails_for_another_reason_is_unknown_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A filesystem without lock support fails every attempt. Reported as
    "held", each leftover lock file on it would be a daemon starting up."""
    import fcntl

    path = tmp_path / "x.lock"
    path.touch()

    def failing_flock(fd: int, operation: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "flock", failing_flock)
    fd = open_lock_fd(path, create=False)
    try:
        with pytest.raises(OSError) as raised:
            try_lock_strict(fd)
        assert raised.value.errno == code
        # The owning callers' contract is unchanged: they did not get it.
        assert try_lock(fd) is False
    finally:
        os.close(fd)

    assert probe_existing_lifetime_lock(path) is LockProbe.UNKNOWN


# ── a lock path that is not a regular file (#1673) ───────────────────────────

_needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


def _special_lock_path(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / "x.lock"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(tmp_path / "pipe")
        _symlink(path, tmp_path / "pipe")
    return path


def _spy_open(monkeypatch: pytest.MonkeyPatch, path: Path) -> list[list[int]]:
    """Record ``[flags]`` for every ``os.open`` of *path* before it runs, and
    append the fd to that entry when it returns one."""
    calls: list[list[int]] = []
    real_open = os.open

    def _open(file, flags, *args, **kwargs):
        if os.fspath(file) != os.fspath(path):
            return real_open(file, flags, *args, **kwargs)
        call = [flags]
        calls.append(call)
        fd = real_open(file, flags, *args, **kwargs)
        call.append(fd)
        return fd

    monkeypatch.setattr(locking.os, "open", _open)
    return calls


@pytest.mark.parametrize("create", [True, False], ids=["creating", "existing-only"])
@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("fifo", marks=_needs_fifo),
        "directory",
        pytest.param("link-to-fifo", marks=_needs_fifo),
    ],
)
def test_a_special_lock_path_is_refused_without_being_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, create: bool
) -> None:
    path = _special_lock_path(tmp_path, kind)
    opened = _spy_open(monkeypatch, path)
    with pytest.raises(NotARegularFileError) as raised:
        open_lock_fd(path, create=create)
    assert raised.value.errno == errno.EINVAL
    assert opened == []


@pytest.mark.skipif(not hasattr(os, "O_NONBLOCK"), reason="no O_NONBLOCK")
@pytest.mark.parametrize("create", [True, False], ids=["creating", "existing-only"])
def test_a_regular_lock_file_is_opened_non_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    path = tmp_path / "x.lock"
    path.touch()
    opened = _spy_open(monkeypatch, path)
    release_lock(open_lock_fd(path, create=create))
    ((flags, _),) = opened
    assert flags & os.O_NONBLOCK


@_needs_fifo
def test_a_descriptor_that_is_not_a_regular_file_is_refused_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path check is made to pass, as for a FIFO swapped in after it.
    path = tmp_path / "x.lock"
    os.mkfifo(path)
    regular = os.stat(__file__)
    real_stat = os.stat

    def _stat(file, *args, **kwargs):
        if os.fspath(file) == os.fspath(path):
            return regular
        return real_stat(file, *args, **kwargs)

    opened = _spy_open(monkeypatch, path)
    monkeypatch.setattr(locking.os, "stat", _stat)
    with pytest.raises(NotARegularFileError):
        open_lock_fd(path, create=False)
    monkeypatch.undo()
    ((_, fd),) = opened
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF


def test_an_fstat_failure_closes_the_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "x.lock"
    path.touch()
    opened = _spy_open(monkeypatch, path)

    def _fstat(fd):
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(locking.os, "fstat", _fstat)
    with pytest.raises(OSError) as raised:
        open_lock_fd(path)
    assert raised.value.errno == errno.EIO
    monkeypatch.undo()
    ((_, fd),) = opened
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF


@_needs_fifo
def test_probes_report_a_fifo_lock_path_as_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before: the creating probe read HELD on macOS (flock ENOTSUP) and FREE
    # on Linux (flock works on a FIFO).
    path = _special_lock_path(tmp_path, "fifo")
    attempts: list[int] = []
    monkeypatch.setattr(daemon_locking, "_try_lock_strict", lambda fd: attempts.append(fd))
    monkeypatch.setattr(daemon_locking, "_try_lock", lambda fd: attempts.append(fd))
    with probe_lifetime_lock(path) as state:
        assert state is LockProbe.UNKNOWN
    assert probe_existing_lifetime_lock(path) is LockProbe.UNKNOWN
    assert attempts == []


@pytest.mark.parametrize("create", [True, False], ids=["creating", "existing-only"])
def test_a_non_regular_descriptor_is_closed_before_the_windows_initialising_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, create: bool
) -> None:
    # Runs the Windows path everywhere: the descriptor check must come before
    # the byte write, and an injected fstat failure alone cannot show that,
    # because the write's own cleanup closes the fd too.
    path = tmp_path / "x.lock"
    path.touch()
    opened = _spy_open(monkeypatch, path)
    directory = os.stat(tmp_path)
    real_fstat = os.fstat

    def _fstat(fd):
        if opened and opened[-1][1:] == [fd]:
            return directory
        return real_fstat(fd)

    writes: list[int] = []
    monkeypatch.setattr(locking.os, "fstat", _fstat)
    monkeypatch.setattr(locking.os, "write", lambda fd, data: writes.append(fd) or len(data))
    monkeypatch.setattr(locking.os, "name", "nt")
    with pytest.raises(NotARegularFileError):
        open_lock_fd(path, create=create)
    monkeypatch.undo()
    assert writes == []
    ((_, fd),) = opened
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF

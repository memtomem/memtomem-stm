"""Tests for ``memtomem_stm.utils.fileio``.

``atomic_write_text``: callers (CLI ``_save``, ``memory_ops.auto_index_response``
and ``extract_and_store``) need both crash-safety (no partial file ever
observable on the target path) and proper cleanup of the temp file on failure.
``read_regular_file``: a special file at the path is refused, never blocked on.
``read_regular_file_with_stat``: the same, plus the state of the file it read.
``read_regular_text``: the same refusal, otherwise what ``Path.read_text`` reads.
"""

from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from helpers import bounded_outcome

from memtomem_stm.utils.fileio import (
    _WIN_REPLACE_ATTEMPTS,
    atomic_write_text,
    open_regular_file_for_append,
    read_regular_file,
    read_regular_file_with_stat,
    read_regular_text,
)


def _bounded_read(path: Path) -> BaseException | bytes:
    """``read_regular_file`` in a daemon thread, so a blocking open fails the test."""
    outcome: list[BaseException | bytes] = []

    def _run() -> None:
        try:
            outcome.append(read_regular_file(path))
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "blocked on a non-regular path"
    (result,) = outcome
    return result


class TestReadRegularFile:
    def test_a_regular_file_is_read(self, tmp_path: Path):
        path = tmp_path / "data.bin"
        path.write_bytes(b"\x00payload\n")
        assert _bounded_read(path) == b"\x00payload\n"

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    def test_a_fifo_is_refused_instead_of_blocking(self, tmp_path: Path):
        path = tmp_path / "data.json"
        os.mkfifo(path)
        result = _bounded_read(path)
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result

    @pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX character device")
    def test_a_device_is_refused_without_being_opened(self, monkeypatch):
        device = Path(os.devnull)
        real_open = os.open
        opened: list[str] = []

        def _spy(file, *args, **kwargs):
            if os.fspath(file) == os.fspath(device):
                opened.append(os.fspath(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(os, "open", _spy)
        result = _bounded_read(device)
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result
        assert opened == []


class TestReadRegularFileWithStat:
    def test_returns_the_bytes_and_the_files_own_stat(self, tmp_path: Path):
        path = tmp_path / "data.json"
        path.write_bytes(b'{"a": 1}')
        os.utime(path, (1_700_000_000, 1_700_000_000))

        data, info = read_regular_file_with_stat(path)

        assert data == b'{"a": 1}'
        assert os.path.samestat(info, path.stat())
        assert info.st_mtime == path.stat().st_mtime == 1_700_000_000

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    def test_a_fifo_is_refused_instead_of_blocking(self, tmp_path: Path):
        path = tmp_path / "data.json"
        os.mkfifo(path)
        outcome: list[BaseException | object] = []

        def _run() -> None:
            try:
                outcome.append(read_regular_file_with_stat(path))
            except BaseException as exc:
                outcome.append(exc)

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(timeout=5.0)
        assert not worker.is_alive(), "blocked on a FIFO"
        (result,) = outcome
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_the_stat_is_the_descriptors_not_the_paths(self, tmp_path: Path, monkeypatch):
        """The path names another file by the time the stat is taken (#1692)."""
        import contextlib

        import memtomem_stm.utils.fileio as fileio

        first = tmp_path / "first.json"
        second = tmp_path / "second.json"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        for target in (first, second):
            os.utime(target, (1_700_000_000, 1_700_000_000))
        link = tmp_path / "config.json"
        link.symlink_to(second)
        real_open = fileio.open_regular_file

        @contextlib.contextmanager
        def opening(target: Path):  # type: ignore[no-untyped-def]
            with real_open(target) as handle:
                if Path(target) == link:
                    # Opened through the link while it named ``second``; it
                    # names ``first`` before the reader sees the handle.
                    link.unlink()
                    link.symlink_to(first)
                yield handle

        monkeypatch.setattr(fileio, "open_regular_file", opening)

        data, info = read_regular_file_with_stat(link)

        assert data == b"second"
        assert os.path.samestat(info, second.stat())
        assert not os.path.samestat(info, link.stat())


def _bounded_append_open(path: Path) -> BaseException | int:
    """``open_regular_file_for_append`` in a daemon thread; a blocking open fails."""
    outcome: list[BaseException | int] = []

    def _run() -> None:
        try:
            outcome.append(open_regular_file_for_append(path))
        except BaseException as exc:
            outcome.append(exc)

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "blocked on a non-regular path"
    (result,) = outcome
    return result


_needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")


class TestOpenRegularFileForAppend:
    def test_a_missing_file_is_created_and_appended_to(self, tmp_path: Path):
        path = tmp_path / "log.jsonl"
        fd = _bounded_append_open(path)
        assert isinstance(fd, int), fd
        try:
            os.write(fd, b"one\n")
        finally:
            os.close(fd)
        fd = open_regular_file_for_append(path)
        try:
            os.write(fd, b"two\n")
        finally:
            os.close(fd)
        # splitlines: the helper keeps the old writer's flags, without O_BINARY,
        # so a Windows text-mode descriptor writes CRLF.
        assert path.read_bytes().splitlines() == [b"one", b"two"]

    def test_the_open_uses_the_old_writer_flags_plus_nonblock(self, tmp_path, monkeypatch):
        # Pinned exactly, on every platform: an added O_BINARY would change the
        # bytes a Windows append writes, which a line-based readback misses.
        path = tmp_path / "log.jsonl"
        real_open = os.open
        calls: list[tuple[int, int]] = []

        def _spy(file, flags, mode=0o777, *args, **kwargs):
            if os.fspath(file) == os.fspath(path):
                calls.append((flags, mode))
            return real_open(file, flags, mode, *args, **kwargs)

        monkeypatch.setattr(os, "open", _spy)
        os.close(open_regular_file_for_append(path, 0o600))
        expected = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NONBLOCK", 0)
        assert calls == [(expected, 0o600)]

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
    def test_a_created_file_gets_the_requested_mode(self, tmp_path: Path):
        path = tmp_path / "log.jsonl"
        old = os.umask(0)
        try:
            os.close(open_regular_file_for_append(path, 0o600))
        finally:
            os.umask(old)
        assert path.stat().st_mode & 0o777 == 0o600

    @_needs_fifo
    def test_a_fifo_is_refused_instead_of_blocking(self, tmp_path: Path):
        path = tmp_path / "log.jsonl"
        os.mkfifo(path)
        result = _bounded_append_open(path)
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result

    @pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX character device")
    def test_a_device_is_refused_without_being_opened(self, monkeypatch):
        device = Path(os.devnull)
        real_open = os.open
        opened: list[str] = []

        def _spy(file, *args, **kwargs):
            if os.fspath(file) == os.fspath(device):
                opened.append(os.fspath(file))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(os, "open", _spy)
        result = _bounded_append_open(device)
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result
        assert opened == []

    @staticmethod
    def _swap_before_open(monkeypatch, path: Path, replace) -> dict:
        """Replace *path* by ``replace(path)`` just before its first ``os.open``.

        Models a swap landing after the stat check: only the open itself and
        the descriptor check can refuse it. Records that the swap ran apart
        from any descriptor the open returned, since a refused open returns
        none.
        """
        real_open = os.open
        seen: dict = {"swapped": False, "fds": []}

        def _hook(file, *args, **kwargs):
            if os.fspath(file) == os.fspath(path) and not seen["swapped"]:
                # Marked first: *replace* may open the path itself.
                seen["swapped"] = True
                path.unlink()
                replace(path)
            fd = real_open(file, *args, **kwargs)
            if os.fspath(file) == os.fspath(path):
                seen["fds"].append(fd)
            return fd

        monkeypatch.setattr(os, "open", _hook)
        return seen

    @_needs_fifo
    def test_a_fifo_swapped_in_with_no_reader_fails_the_open(self, tmp_path, monkeypatch):
        path = tmp_path / "log.jsonl"
        path.write_bytes(b"")
        seen = self._swap_before_open(monkeypatch, path, os.mkfifo)
        result = _bounded_append_open(path)
        assert seen["swapped"], "the swap did not run"
        # The non-blocking open is what turns this into an error instead of a hang.
        assert isinstance(result, OSError) and result.errno == errno.ENXIO, result
        assert seen["fds"] == []

    @_needs_fifo
    def test_a_fifo_swapped_in_with_a_reader_is_refused_and_closed(self, tmp_path, monkeypatch):
        path = tmp_path / "log.jsonl"
        path.write_bytes(b"")
        readers: list[int] = []
        # Taken before the hook replaces os.open, so the reader's own open is
        # not mistaken for the writer's.
        real_open = os.open

        def _fifo_with_reader(p: Path) -> None:
            os.mkfifo(p)
            readers.append(real_open(p, os.O_RDONLY | os.O_NONBLOCK))

        seen = self._swap_before_open(monkeypatch, path, _fifo_with_reader)
        real_close = os.close
        closed: list[int] = []

        def _close_spy(fd):
            closed.append(fd)
            return real_close(fd)

        monkeypatch.setattr(os, "close", _close_spy)
        try:
            result = _bounded_append_open(path)
        finally:
            for fd in readers:
                real_close(fd)
        assert seen["swapped"], "the swap did not run"
        # With a reader the open succeeds, so only the descriptor check refuses.
        assert isinstance(result, OSError) and result.errno == errno.EINVAL, result
        (writer_fd,) = seen["fds"]
        assert closed.count(writer_fd) == 1

    def test_a_failed_fstat_closes_the_descriptor(self, tmp_path, monkeypatch):
        path = tmp_path / "log.jsonl"
        real_open, real_close = os.open, os.close
        opened: list[int] = []
        closed: list[int] = []

        def _open_spy(file, *args, **kwargs):
            fd = real_open(file, *args, **kwargs)
            if os.fspath(file) == os.fspath(path):
                opened.append(fd)
            return fd

        def _close_spy(fd):
            closed.append(fd)
            return real_close(fd)

        real_fstat = os.fstat

        def _fail_fstat(fd):
            # Only the helper's descriptor: other code (pytest's own I/O
            # included) calls os.fstat while this patch is in place.
            if fd in opened:
                raise OSError(errno.EIO, "Input/output error")
            return real_fstat(fd)

        monkeypatch.setattr(os, "open", _open_spy)
        monkeypatch.setattr(os, "close", _close_spy)
        monkeypatch.setattr(os, "fstat", _fail_fstat)
        with pytest.raises(OSError) as raised:
            open_regular_file_for_append(path)
        assert raised.value.errno == errno.EIO
        (fd,) = opened
        assert closed.count(fd) == 1

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_a_dangling_symlink_creates_its_target(self, tmp_path: Path):
        # Kept as it was before the guard: the link reads as missing, so the
        # create follows it.
        target = tmp_path / "target.jsonl"
        link = tmp_path / "log.jsonl"
        link.symlink_to(target)
        os.close(open_regular_file_for_append(link))
        assert target.is_file()


class TestReadRegularText:
    @pytest.mark.parametrize(
        "raw", [b"a\nb\n", b"a\r\nb\r\n", b"a\rb\r", b"\xef\xbb\xbfa\r\n"], ids=repr
    )
    def test_reads_what_read_text_reads(self, tmp_path: Path, raw: bytes):
        path = tmp_path / "config.json"
        path.write_bytes(raw)
        assert read_regular_text(path) == path.read_text(encoding="utf-8")

    def test_undecodable_bytes_raise_unicode_decode_error(self, tmp_path: Path):
        path = tmp_path / "config.json"
        path.write_bytes(b"{}\xff")
        with pytest.raises(UnicodeDecodeError) as exc_info:
            read_regular_text(path)
        assert exc_info.value.start == 2

    def test_a_missing_file_raises_file_not_found(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            read_regular_text(tmp_path / "absent.json")

    def test_a_directory_is_refused(self, tmp_path: Path):
        with pytest.raises(OSError) as exc_info:
            read_regular_text(tmp_path)
        assert exc_info.value.errno == errno.EINVAL

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX FIFO")
    def test_a_fifo_is_refused_instead_of_blocking(self, tmp_path: Path):
        """In a child, so a regression that blocks is killed, not left running."""
        path = tmp_path / "config.json"
        os.mkfifo(path)
        outcome = bounded_outcome(
            "import sys; from pathlib import Path\n"
            "from memtomem_stm.utils.fileio import read_regular_text\n"
            "try:\n"
            "    read_regular_text(Path(sys.argv[1]))\n"
            "except OSError as exc:\n"
            "    print(exc.errno)",
            str(path),
        )
        assert outcome == str(errno.EINVAL)


class TestAtomicWriteText:
    def test_basic_write(self, tmp_path: Path):
        target = tmp_path / "out.txt"
        atomic_write_text(target, "hello")
        assert target.read_text(encoding="utf-8") == "hello"

    def test_overwrite_existing(self, tmp_path: Path):
        target = tmp_path / "out.txt"
        target.write_text("old", encoding="utf-8")
        atomic_write_text(target, "new")
        assert target.read_text(encoding="utf-8") == "new"

    def test_unicode_round_trip(self, tmp_path: Path):
        target = tmp_path / "out.txt"
        payload = "한글 + emoji 🚀 + accents éàü"
        atomic_write_text(target, payload)
        assert target.read_text(encoding="utf-8") == payload

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="NTFS doesn't expose POSIX mode bits; ACL is the right primitive",
    )
    def test_mode_applied(self, tmp_path: Path):
        target = tmp_path / "secret.json"
        atomic_write_text(target, "{}", mode=0o600)
        # Bottom 9 bits = permission bits.
        assert (target.stat().st_mode & 0o777) == 0o600

    def test_durable_false_does_not_fsync(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """#585 — the default (durable=False) never calls os.fsync (no extra
        disk flush on the hot path)."""
        calls: list[int] = []
        monkeypatch.setattr("memtomem_stm.utils.fileio.os.fsync", lambda fd: calls.append(fd))
        atomic_write_text(tmp_path / "out.txt", "hello")
        assert calls == []

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="directory fsync is POSIX-only",
    )
    def test_durable_true_fsyncs_file_and_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """#585 — durable=True fsyncs the temp file (before rename) and the
        parent directory (after), so the write survives power loss."""
        fsynced: list[int] = []
        real_fsync = os.fsync
        monkeypatch.setattr(
            "memtomem_stm.utils.fileio.os.fsync",
            lambda fd: (fsynced.append(fd), real_fsync(fd))[0],
        )
        target = tmp_path / "cfg.json"
        atomic_write_text(target, "{}", durable=True)
        assert target.read_text() == "{}"
        # At least two fsyncs: the temp file fd and the parent-dir fd.
        assert len(fsynced) >= 2

    def test_durable_true_dir_fsync_failure_does_not_break_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A directory fsync failure is best-effort — the write that already
        landed via os.replace must still succeed."""
        real_fsync = os.fsync

        def flaky_fsync(fd: int):
            # Fail only the directory fsync (a dir fd isn't the temp file's).
            try:
                os.fstat(fd)
            except OSError:
                raise
            # Distinguish dir from file by checking if it's a directory fd.
            import stat as _stat

            if _stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("simulated dir fsync failure")
            return real_fsync(fd)

        monkeypatch.setattr("memtomem_stm.utils.fileio.os.fsync", flaky_fsync)
        target = tmp_path / "cfg.json"
        atomic_write_text(target, "payload", durable=True)
        assert target.read_text() == "payload"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="NTFS doesn't expose POSIX mode bits; ACL is the right primitive",
    )
    def test_no_mode_inherits_mkstemp_default(self, tmp_path: Path):
        """When ``mode`` is None we don't ``chmod`` — the file keeps the
        mode ``tempfile.mkstemp`` assigned, which is ``0o600`` on POSIX.
        This is intentional: even non-sensitive callers (e.g.
        ``memory_ops``) get a private file by default rather than a
        permissive one. Document the contract here so the next person
        reading "mode=None" doesn't assume it means "system default"."""
        target = tmp_path / "out.txt"
        atomic_write_text(target, "x")
        # On POSIX, ``mkstemp`` always opens the file at 0o600. We only
        # assert the upper bits aren't more permissive — a future change
        # that loosens the default would trip this.
        bits = target.stat().st_mode & 0o077
        assert bits == 0, f"unexpected world/group bits: {oct(bits)}"

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="NTFS doesn't expose POSIX mode bits; ACL is the right primitive",
    )
    def test_no_mode_does_not_inherit_existing_permissions(self, tmp_path: Path):
        """``mode=None`` stays private on overwrite too: a loose existing
        file is not a reason to keep it loose. A caller that must keep a
        file's mode (a host config the user owns) stats it and passes
        ``mode`` itself, so the helper never widens a secret-bearing file."""
        target = tmp_path / "settings.json"
        target.write_text("{}", encoding="utf-8")
        os.chmod(target, 0o644)
        atomic_write_text(target, '{"updated": true}')
        assert (target.stat().st_mode & 0o777) == 0o600

    def test_ensure_parent_creates_missing_dirs(self, tmp_path: Path):
        target = tmp_path / "deep" / "nested" / "file.txt"
        atomic_write_text(target, "x")
        assert target.read_text(encoding="utf-8") == "x"

    def test_ensure_parent_false_requires_existing_parent(self, tmp_path: Path):
        target = tmp_path / "missing-dir" / "file.txt"
        with pytest.raises(FileNotFoundError):
            atomic_write_text(target, "x", ensure_parent=False)

    def test_replace_failure_leaves_target_untouched_and_cleans_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """If ``os.replace`` raises mid-write (simulated disk full), the
        original file must be intact and no leftover ``.tmp`` may remain."""
        target = tmp_path / "out.txt"
        target.write_text("original", encoding="utf-8")

        def boom(*args, **kwargs):
            raise OSError("simulated disk full")

        monkeypatch.setattr("memtomem_stm.utils.fileio.os.replace", boom)

        with pytest.raises(OSError, match="simulated disk full"):
            atomic_write_text(target, "new")

        assert target.read_text(encoding="utf-8") == "original"
        leftovers = list(target.parent.glob(target.name + ".*.tmp"))
        assert leftovers == [], f"tempfile not cleaned up: {leftovers}"

    def test_concurrent_reader_never_sees_partial(self, tmp_path: Path):
        """A reader looping ``read_text`` while a writer flips the same path
        between two distinct payloads must only ever observe a complete
        payload, never a truncation or in-flight write. This is the actual
        property the indexer/hot-reload watcher relies on."""
        target = tmp_path / "race.txt"
        small = "small"
        big = "B" * 50_000  # large enough that a non-atomic write would split
        target.write_text(small, encoding="utf-8")

        seen: list[str] = []
        stop = threading.Event()

        def reader():
            # On Windows, two distinct sharing-violation races can fire here:
            # (a) the reader's `open()` is denied during `os.replace()`'s rename
            # window — we let `PermissionError` propagate out of the inner loop
            # so the reader voluntarily stands down on the first hit; (b) the
            # writer's `os.replace()` itself fails because the reader still
            # holds a file handle, which the P1d (#307) retry loop tries to
            # ride out across 10 × 5 ms. The 1 ms yield below is what makes
            # case (b) survivable — without it, the reader re-opens the file
            # so quickly that every retry slot lands on a held handle and the
            # writer exhausts its budget. 1 ms is small enough to keep the
            # stress test (≈80 reads per writer flip on macOS) but large
            # enough that at least one of the writer's retries falls in a gap
            # where the reader is sleeping rather than holding a handle.
            try:
                while not stop.is_set():
                    try:
                        seen.append(target.read_text(encoding="utf-8"))
                    except FileNotFoundError:
                        pass
                    time.sleep(0.001)
            except PermissionError:
                pass

        t = threading.Thread(target=reader)
        t.start()
        try:
            for _ in range(40):
                atomic_write_text(target, big)
                atomic_write_text(target, small)
        finally:
            stop.set()
            t.join()

        # Every observation must be one of the two complete payloads.
        bad = [s for s in seen if s not in (small, big)]
        assert not bad, f"observed {len(bad)} partial reads, e.g. len={len(bad[0])}"

    def test_windows_retries_transient_permission_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """On Windows, ``MoveFileEx`` raises ``PermissionError`` (``WinError 5``)
        when a concurrent reader holds a transient handle on the destination.
        The retry loop must ride out a short burst of failures and succeed
        without surfacing the error to the caller. Pinned cross-platform by
        forcing ``sys.platform == "win32"`` so the POSIX CI leg also exercises
        the retry path."""
        monkeypatch.setattr("memtomem_stm.utils.fileio.sys.platform", "win32")

        real_replace = os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 3:
                raise PermissionError(5, "Access is denied", str(dst))
            real_replace(src, dst)

        monkeypatch.setattr("memtomem_stm.utils.fileio.os.replace", flaky)

        target = tmp_path / "out.txt"
        atomic_write_text(target, "payload")

        assert target.read_text(encoding="utf-8") == "payload"
        assert calls["n"] == 4, f"expected 3 retries + 1 success, got {calls['n']} calls"

    def test_windows_retry_gives_up_after_bounded_attempts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Bound on the retry loop — if ``os.replace`` keeps failing with
        ``PermissionError``, surface it to the caller rather than stalling
        forever. The exact attempt count is sourced from
        ``_WIN_REPLACE_ATTEMPTS`` so a future tuning of the budget keeps
        this test honest."""
        monkeypatch.setattr("memtomem_stm.utils.fileio.sys.platform", "win32")

        calls = {"n": 0}

        def always_locked(src, dst):
            calls["n"] += 1
            raise PermissionError(5, "Access is denied", str(dst))

        monkeypatch.setattr("memtomem_stm.utils.fileio.os.replace", always_locked)

        target = tmp_path / "out.txt"
        with pytest.raises(PermissionError):
            atomic_write_text(target, "payload")

        assert calls["n"] == _WIN_REPLACE_ATTEMPTS, (
            f"expected {_WIN_REPLACE_ATTEMPTS} attempts, got {calls['n']}"
        )
        # Temp must still be cleaned up despite the exhaustion path.
        assert list(tmp_path.glob(target.name + ".*.tmp")) == []


class TestSaveProxyConfigStillAtomic:
    """Regression for PR #115: the CLI's ``_save`` was migrated to use
    ``atomic_write_text`` — the externally-observable behaviour
    (``stm_proxy.json`` ends up with mode 0o600 and JSON content) must
    not have drifted.
    """

    def test_save_writes_json_at_mode_0o600(self, tmp_path: Path):
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"
        _save(target, {"enabled": True, "upstream_servers": {"x": {"prefix": "x"}}})

        if sys.platform != "win32":
            # NTFS doesn't expose POSIX mode bits; ACL is the right primitive.
            assert (target.stat().st_mode & 0o777) == 0o600
        assert "upstream_servers" in target.read_text(encoding="utf-8")
        # No leftover tempfile.
        assert list(target.parent.glob("stm_proxy.json.*.tmp")) == []

    def test_save_overwrite_does_not_duplicate(self, tmp_path: Path):
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"
        _save(target, {"enabled": True, "upstream_servers": {}})
        _save(target, {"enabled": False, "upstream_servers": {"y": {"prefix": "y"}}})

        body = target.read_text(encoding="utf-8")
        assert '"enabled": false' in body
        assert '"y"' in body
        # First payload is fully replaced (no merged JSON, no leftover keys).
        assert '"enabled": true' not in body

    def test_save_failure_preserves_old_content(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from memtomem_stm.cli._write_lock import ConfigWriteError
        from memtomem_stm.cli.proxy import _save

        target = tmp_path / "stm_proxy.json"
        _save(target, {"enabled": True, "upstream_servers": {}})
        original = target.read_text(encoding="utf-8")

        monkeypatch.setattr(
            "memtomem_stm.utils.fileio.os.replace",
            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
        )

        # ``_save`` folds the OSError into the error the CLI renders (#1176);
        # the cause is kept, and the target is still untouched.
        with pytest.raises(ConfigWriteError) as info:
            _save(target, {"enabled": False, "upstream_servers": {"z": {"prefix": "z"}}})

        assert isinstance(info.value.__cause__, OSError)
        assert target.read_text(encoding="utf-8") == original


class TestMemoryOpsUsesAtomicWrite:
    """``auto_index_response`` and ``extract_and_store`` write Markdown
    files that the auto-indexer immediately reads — a partial file would
    poison the index. Verify both paths now route through
    ``atomic_write_text`` (no leftover ``.tmp`` fragments after a normal
    write, no truncated-then-flushed window)."""

    @pytest.mark.asyncio
    async def test_auto_index_response_writes_atomically(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from memtomem_stm.proxy.config import AutoIndexConfig
        from memtomem_stm.proxy.memory_ops import auto_index_response

        # Stub indexer
        class _Stats:
            indexed_chunks = 0

        class _Indexer:
            async def index_file(self, *_a, **_k):
                return _Stats()

        cfg = AutoIndexConfig(
            enabled=True,
            memory_dir=tmp_path / "mem",
            namespace="ns/{server}/{tool}",
        )
        (tmp_path / "mem").mkdir()

        await auto_index_response(
            index_engine=_Indexer(),
            ai_cfg=cfg,
            server="srv",
            tool="t",
            arguments={"q": "x"},
            text="payload",
            agent_summary="ok",
        )

        files = list((tmp_path / "mem").iterdir())
        assert any(f.suffix == ".md" for f in files), files
        # No tempfile residue from the atomic write.
        assert not any(f.name.endswith(".tmp") for f in files), files

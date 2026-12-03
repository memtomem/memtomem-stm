"""A timed-out host CLI call takes its whole process tree down with it (#1704).

The ``claude`` launcher Volta installs is not the process that does the work: on
timeout ``subprocess.run`` killed the launcher and the worker lived on with PPID 1,
still blocked on whatever stopped it (a FIFO ``~/.claude.json``, in the report).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from memtomem_stm.cli import proxy
from helpers import bounded_outcome

RUNNERS = ["_run_claude_mcp", "_run_codex_mcp"]

# The worker holds an exclusive lock for as long as it lives, so "is it gone?" is
# answered by the kernel (a dead process, zombie or not, holds no locks) instead of by
# a pid that may have been recycled. It stops on its own after 60 s, or as soon as the
# test writes ``stop`` — the test never signals a pid.
_WORKER = """
import fcntl, os, sys, time
d = sys.argv[1]
fd = os.open(os.path.join(d, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
open(os.path.join(d, "ready"), "w").close()
deadline = time.monotonic() + 60
while time.monotonic() < deadline and not os.path.exists(os.path.join(d, "stop")):
    time.sleep(0.1)
"""

# ``wait``: the launcher blocks on its worker (the Volta shape). ``exit``: the launcher
# exits at once and the worker keeps the capture pipe open (a zombie group leader).
_LAUNCHER = """
import subprocess, sys
mode, worker, d = sys.argv[1:4]
child = subprocess.Popen([sys.executable, "-I", worker, d])
if mode == "wait":
    child.wait()
"""

_CALL = """
import fcntl, os, signal, subprocess, sys, time
from memtomem_stm.cli import proxy
# The group kill needs SIGCHLD at its default; a disposition inherited from
# whoever launched pytest would select the plain-run fallback instead.
signal.signal(signal.SIGCHLD, signal.SIG_DFL)
runner, launcher, mode, worker, d = sys.argv[1:6]
try:
    getattr(proxy, runner)([sys.executable, "-I", launcher, mode, worker, d], timeout=3)
except subprocess.TimeoutExpired:
    pass
else:
    print("no-timeout")
    raise SystemExit
if not os.path.exists(os.path.join(d, "ready")):
    print("not-ready")
    raise SystemExit
fd = os.open(os.path.join(d, "lock"), os.O_RDWR)
deadline = time.monotonic() + 3
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        if time.monotonic() > deadline:
            print("alive")
            break
        time.sleep(0.05)
    else:
        print("gone")
        break
"""


def _wait_for_lock_release(lock: Path, *, bound: float = 5.0) -> None:
    import fcntl  # POSIX-only; the caller is skipped on Windows

    fd = os.open(lock, os.O_RDWR)
    try:
        deadline = time.monotonic() + bound
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() > deadline:
                    pytest.fail(f"worker still holds {lock} {bound}s after stop")
                time.sleep(0.05)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX (#1704)")
@pytest.mark.parametrize("mode", ["wait", "exit"])
@pytest.mark.parametrize("runner", RUNNERS)
def test_timeout_kills_the_worker_the_launcher_started(
    runner: str, mode: str, tmp_path: Path
) -> None:
    launcher = tmp_path / "launcher.py"
    launcher.write_text(_LAUNCHER)
    worker = tmp_path / "worker.py"
    worker.write_text(_WORKER)
    state = tmp_path / "state"
    state.mkdir()
    try:
        outcome = bounded_outcome(_CALL, runner, str(launcher), mode, str(worker), str(state))
    finally:
        (state / "stop").touch()
        if (state / "ready").exists():
            _wait_for_lock_release(state / "lock")
    assert outcome == "gone"


_BYTES = """
import sys
sys.stdout.buffer.write(b"\\xc3\\xa9 \\xff")
sys.stderr.buffer.write(b"\\xc3\\xa9 \\xff")
sys.exit(3)
"""


_DECODE = """
import json, signal, sys
from memtomem_stm.cli import proxy
# An inherited ignored SIGCHLD lets the kernel reap the child on Linux, and then
# CPython reports exit status 0 whichever runner path is taken; pin the default.
if hasattr(signal, "SIGCHLD"):
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
result = getattr(proxy, sys.argv[1])([sys.executable, "-I", sys.argv[2]])
print(json.dumps([result.returncode, result.stdout, result.stderr]))
"""


@pytest.mark.parametrize("runner", RUNNERS)
def test_output_is_decoded_as_utf8_with_replacement(runner: str, tmp_path: Path) -> None:
    script = tmp_path / "bytes.py"
    script.write_text(_BYTES)
    outcome = json.loads(bounded_outcome(_DECODE, runner, str(script)))
    assert outcome == [3, "é �", "é �"]


@pytest.mark.parametrize("runner", RUNNERS)
def test_subprocess_boundary_gets_explicit_utf8(
    runner: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The decoding test above also passes with the locale default on a UTF-8
    machine; this pins the explicit codec at the call the runner makes (#302)."""
    seen: list[dict[str, object]] = []
    if sys.platform == "win32":
        real_run = subprocess.run

        def spy_run(*args: object, **kwargs: object) -> object:
            seen.append(kwargs)
            return real_run(*args, **kwargs)  # type: ignore[call-overload]

        monkeypatch.setattr(proxy.subprocess, "run", spy_run)
    else:
        real_popen = subprocess.Popen

        def spy_popen(*args: object, **kwargs: object) -> object:
            seen.append(kwargs)
            return real_popen(*args, **kwargs)  # type: ignore[call-overload]

        monkeypatch.setattr(proxy.subprocess, "Popen", spy_popen)
    script = tmp_path / "ok.py"
    script.write_text("")
    if sys.platform != "win32":
        # Select the group-kill path whatever SIGCHLD disposition pytest inherited,
        # without changing the real one.
        monkeypatch.setattr(proxy.signal, "getsignal", lambda _sig: signal.SIG_DFL)
    getattr(proxy, runner)([sys.executable, "-I", str(script)])
    kwargs = seen[0]
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["text"] is True
    if sys.platform != "win32":
        assert kwargs["start_new_session"] is True


_FOREIGN_SIGCHLD = """
import signal, subprocess, sys
from memtomem_stm.cli import proxy
runner, disposition = sys.argv[1:3]
if disposition == "ignore":
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
else:
    signal.signal(signal.SIGCHLD, lambda *_: None)
seen = []
real_popen = subprocess.Popen
def spy(*args, **kwargs):
    seen.append(kwargs.get("start_new_session", False))
    return real_popen(*args, **kwargs)
subprocess.Popen = spy
getattr(proxy, runner)([sys.executable, "-I", "-c", ""])
print(seen[0])
"""


@pytest.mark.skipif(sys.platform == "win32", reason="no SIGCHLD on Windows")
@pytest.mark.parametrize("disposition", ["ignore", "handler"])
@pytest.mark.parametrize("runner", RUNNERS)
def test_foreign_sigchld_keeps_the_plain_run(runner: str, disposition: str) -> None:
    """With SIGCHLD ignored the kernel reaps the launcher, and a handler may
    ``waitpid`` it, behind Popen's back. Then an unset ``returncode`` no longer
    proves its pid — the group id — is still ours, and the runner makes the call
    exactly as before (#1704)."""
    assert bounded_outcome(_FOREIGN_SIGCHLD, runner, disposition) == "False"


class _Pipe:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _InterruptedCleanup:
    """A ``Popen`` that times out, then is interrupted again while being waited for."""

    def __init__(self, cmd: list[str], **kwargs: object) -> None:
        self.args = cmd
        self.pid = 2_000_000_000  # the test stubs ``killpg``; nothing is signalled
        self.returncode = 0  # reaped: the runner must not signal the pid's group
        self.stdin = _Pipe()  # as with ``stdin=subprocess.PIPE``
        self.stdout = _Pipe()
        self.stderr = _Pipe()

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        raise subprocess.TimeoutExpired(self.args, timeout or 0)

    def wait(self, timeout: float | None = None) -> int:
        raise KeyboardInterrupt


@pytest.mark.skipif(sys.platform == "win32", reason="the group-kill path is POSIX")
def test_interrupted_cleanup_still_closes_the_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[_InterruptedCleanup] = []

    def popen(cmd: list[str], **kwargs: object) -> _InterruptedCleanup:
        made.append(_InterruptedCleanup(cmd, **kwargs))
        return made[0]

    signalled: list[tuple[int, int]] = []
    monkeypatch.setattr(proxy.subprocess, "Popen", popen)
    monkeypatch.setattr(proxy.os, "killpg", lambda pgid, sig: signalled.append((pgid, sig)))
    monkeypatch.setattr(proxy.signal, "getsignal", lambda _sig: signal.SIG_DFL)
    with pytest.raises(KeyboardInterrupt):
        proxy._run_cli_tree(["claude"], timeout=1, cwd=None, stdin=None)
    assert made[0].stdin.closed and made[0].stdout.closed and made[0].stderr.closed
    assert signalled == []  # the leader was already reaped: its pid proves nothing

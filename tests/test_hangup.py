"""A closed terminal must end the app even when SIGHUP is ignored.

Regression: with ``SIGHUP = SIG_IGN`` inherited from the parent, after the
terminal closed Textual's input thread spun on ``select``/``read``
returning EOF and held one core at 100% forever.
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time

import pytest

from dunders.hangup import tty_hung_up

pty = pytest.importorskip("pty")
termios = pytest.importorskip("termios")
fcntl = pytest.importorskip("fcntl")


def test_tty_hung_up_only_after_master_closes():
    master, slave = pty.openpty()
    try:
        assert tty_hung_up(slave) is False
        os.close(master)
        master = -1
        assert tty_hung_up(slave) is True
    finally:
        os.close(slave)
        if master != -1:
            os.close(master)


def _drain(master: int, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                os.read(master, 65536)
            except OSError:
                return


def test_app_exits_when_terminal_closes_with_sighup_ignored(tmp_path):
    target = tmp_path / "x.txt"
    target.write_text("hello\n")
    master, slave = pty.openpty()

    def preexec() -> None:
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    env = dict(os.environ, TERM="xterm-256color", DUNDERS_CELL_PROBE="0")
    proc = subprocess.Popen(
        [sys.executable, "-c", "from dunders.main import main; main()", str(target)],
        stdin=slave, stdout=slave, stderr=slave, preexec_fn=preexec, env=env,
    )
    os.close(slave)
    try:
        _drain(master, 4.0)
        assert proc.poll() is None, "app quit while its terminal was still open"
        os.close(master)
        master = -1
        proc.wait(timeout=10)
    finally:
        if master != -1:
            os.close(master)
        if proc.poll() is None:
            proc.kill()
            proc.wait()


_LEADER = """
import os, signal, subprocess, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
child = subprocess.Popen(sys.argv[2:])  # inherits SIGHUP = SIG_IGN
signal.signal(signal.SIGHUP, signal.SIG_DFL)  # the leader dies on hangup
open(sys.argv[1], "w").write(str(child.pid))
time.sleep(600)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_app_exits_after_session_leader_dies_and_tty_is_revoked(tmp_path):
    """The field case: the app is a child in someone else's session.

    The session leader dies with the terminal, the kernel revokes the tty and
    the app is left with no controlling terminal (``??`` in ``ps``).
    """
    target = tmp_path / "x.txt"
    target.write_text("hello\n")
    pidfile = tmp_path / "child.pid"
    master, slave = pty.openpty()

    def preexec() -> None:
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    app_cmd = [sys.executable, "-c", "from dunders.main import main; main()", str(target)]
    leader = subprocess.Popen(
        [sys.executable, "-c", _LEADER, str(pidfile), *app_cmd],
        stdin=slave, stdout=slave, stderr=slave, preexec_fn=preexec,
        env=dict(os.environ, TERM="xterm-256color"),
    )
    os.close(slave)
    child = None
    try:
        _drain(master, 4.0)
        child = int(pidfile.read_text())
        assert _alive(child), "app quit while its terminal was still open"
        os.close(master)
        master = -1
        leader.wait(timeout=5)
        deadline = time.monotonic() + 10
        while _alive(child) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not _alive(child), "app kept running after its terminal was revoked"
    finally:
        if master != -1:
            os.close(master)
        if leader.poll() is None:
            leader.kill()
            leader.wait()
        if child is not None and _alive(child):
            os.kill(child, signal.SIGKILL)

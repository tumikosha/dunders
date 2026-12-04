"""Detect a terminal that has gone away under a running TUI.

When the terminal window closes, the kernel hangs up the tty and sends
SIGHUP. When SIGHUP is ignored (``SIG_IGN`` inherited from the parent) or
never delivered, nothing ends the process, and Textual's input thread then
spins forever: ``select`` reports the dead fd
readable, ``read`` returns ``b''``, and the loop only breaks out of the inner
``for``. One core sits at 100% until someone kills the process.

``tty_hung_up`` asks ``poll`` for ``POLLHUP`` without reading, so it never
steals keystrokes from the input thread. On a live tty the flag is clear.
"""

from __future__ import annotations

import os
import select
import sys


def tty_hung_up(fd: int) -> bool:
    """True when ``fd`` is a terminal whose other end has hung up."""
    poll = getattr(select, "poll", None)
    if poll is None:  # Windows: no poll(), and no SIGHUP problem either
        return False
    try:
        poller = poll()
        poller.register(fd, select.POLLIN)
        events = poller.poll(0)
    except (OSError, ValueError):
        return False
    return any(mask & (select.POLLHUP | select.POLLNVAL) for _, mask in events)


def stdin_tty_fd() -> int | None:
    """The fd Textual reads keys from, or None when stdin is not a terminal."""
    stdin = sys.__stdin__
    if stdin is None:
        return None
    try:
        fd = stdin.fileno()
    except (OSError, ValueError):
        return None
    return fd if os.isatty(fd) else None
